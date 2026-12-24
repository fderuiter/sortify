"""Report dialogs: extraction preview, report export and the audit report."""

import asyncio
import contextlib
import logging
import os
from pathlib import Path
from typing import Any

from rich.text import Text
from textual import on, work
from textual.app import AppError, ComposeResult, ScreenError
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.coordinate import Coordinate
from textual.css.query import QueryError
from textual.widgets import (
    Button,
    DataTable,
    Input,
    Label,
    Select,
    Static,
    TabbedContent,
    TabPane,
)
from textual.worker import WorkerError

from app.core.exceptions import SortifyBaseError
from app.ui.heading import Heading
from app.ui.layout import ModalActionBar, ModalBox, ResponsiveModalScreen
from app.ui.markup_utils import literal_content
from app.ui.notifications import TROUBLESHOOTING_URL
from app.ui.widgets.density_slider import DensitySlider

logger = logging.getLogger(__name__)


class ExtractionPreviewModal(ResponsiveModalScreen[int | None]):
    """Modal dialog for inspecting sanitized document text and PDF page extraction density."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .preview-modal-box {
        max-width: 84;
        min-width: 35;
        max-height: 92%;
    }
    .hidden {
        display: none;
    }
    .file-path-label {
        color: $text-muted;
        margin-bottom: 1;
    }
    .diagnostic-banner {
        width: 100%;
        height: auto;
        margin-bottom: 1;
        padding: 0 1;
        border: solid $warning;
        color: $warning;
    }
    .diagnostic-banner-error {
        border: solid $error;
        color: $error;
    }
    .field-label {
        margin-top: 1;
        text-style: bold;
    }
    #pdf-density-section {
        height: auto;
    }
    .preview-table {
        height: auto;
        min-height: 4;
        max-height: 8;
        margin-top: 1;
        margin-bottom: 1;
        border: solid $primary-lighten-2;
    }
    .threshold-row {
        height: 3;
        align: left middle;
    }
    .narrow-input {
        width: 12;
        margin-right: 1;
    }
    .preview-text-box {
        width: 100%;
        height: auto;
        min-height: 3;
        max-height: 7;
        overflow-y: auto;
        margin-top: 0;
        padding: 0 1;
        border: solid $accent;
        color: $text;
    }
    ExtractionPreviewModal {
        &.compact .preview-modal-box, &.narrow .preview-modal-box {
            padding: 0 1;
            width: 96%;
        }
        &.compact .modal-title {
            margin-bottom: 0;
        }
        &.compact .file-path-label {
            margin-bottom: 0;
        }
        &.compact .diagnostic-banner {
            margin-bottom: 0;
            padding: 0;
            border: none;
        }
        &.compact .field-label {
            margin-top: 0;
        }
        &.compact .preview-table {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact .threshold-row {
            height: 1;
        }
        &.compact .narrow-input {
            height: 1;
            border: none;
        }
        &.compact .preview-text-box {
            min-height: 2;
            max-height: 4;
        }
        &.compact .button-row {
            margin-top: 0;
        }
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
            margin: 0;
        }
    }
    """

    MAX_PREVIEW_CHARS: int = 8000

    def __init__(
        self,
        file_path: str,
        settings: Any,
        db: Any = None,
        base_dir: str | None = None,
        *,
        read_only: bool = False,
    ) -> None:
        super().__init__()
        self.file_path = file_path
        self.settings = settings
        self.db = db
        self.base_dir = base_dir
        self.read_only = read_only
        self.is_pdf = str(file_path).lower().endswith(".pdf")
        self.initial_threshold = getattr(settings, "PDF_TEXT_DENSITY_THRESHOLD", 50)
        self.current_threshold = self.initial_threshold
        self.page_data: list[dict] = []
        self.sanitized_text: str = ""
        self.text_source: str = "missing"
        self.ocr_ready: bool = True
        self.ocr_state: dict[str, Any] = {}
        self.extraction_status: str | None = None
        self.is_encrypted: bool = False
        self._preview_busy_token: dict[str, Any] | None = None

    def compose(self) -> ComposeResult:
        """Compose modal dialog children widgets."""
        heading_title = (
            "PDF Extraction Strategy Preview"
            if self.is_pdf
            else "Document Extraction Preview"
        )
        pdf_section_cls = "" if self.is_pdf else "hidden"
        with ModalBox(classes="preview-modal-box modal-box"):
            yield Heading(
                heading_title,
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Vertical(classes="modal-body"):
                yield Label(
                    f"File: {os.path.basename(self.file_path)}",
                    classes="file-path-label",
                )
                yield Static(
                    "",
                    id="preview-diagnostic-banner",
                    classes="diagnostic-banner hidden",
                    markup=False,
                )

                with Vertical(id="pdf-density-section", classes=pdf_section_cls):
                    yield Label(
                        "Density Threshold (chars/page):", classes="field-label"
                    )
                    with Horizontal(classes="threshold-row"):
                        thresh_inp = Input(
                            value=str(self.current_threshold),
                            placeholder="Density Threshold (chars/page)",
                            name="Density Threshold",
                            id="preview-input-threshold",
                            classes="narrow-input",
                        )
                        thresh_inp.tooltip = (
                            "Adjust PDF text density threshold in characters per page"
                        )
                        setattr(thresh_inp, "label", "Density Threshold (chars/page)")
                        yield thresh_inp
                        slider = DensitySlider(
                            value=self.current_threshold,
                            min_value=0,
                            max_value=500,
                            step=5,
                            announce_formatter=self._format_slider_announcement,
                            id="preview-slider-threshold",
                        )
                        slider.tooltip = "Adjust PDF text density threshold slider"
                        yield slider

                    yield DataTable(id="preview-table", classes="preview-table")
                    yield Label("", id="preview-summary-label")

                yield Label(
                    "Sanitized Extracted Text:",
                    classes="field-label",
                    id="preview-text-heading",
                )
                yield Static(
                    "",
                    id="preview-extracted-text",
                    classes="preview-text-box",
                    markup=False,
                )

            with Horizontal(classes="button-row"):
                cancel_label = (
                    "Cancel" if (self.is_pdf and not self.read_only) else "Close"
                )
                btn_cancel = Button(
                    cancel_label, id="btn-preview-cancel", variant="default"
                )
                btn_cancel.tooltip = "Close preview dialog without saving settings"
                yield btn_cancel
                if self.is_pdf and not self.read_only:
                    btn_save = Button(
                        "Save & Apply", id="btn-preview-save", variant="primary"
                    )
                    btn_save.tooltip = "Save density threshold to settings and apply"
                    yield btn_save

    def _scrub_preview_string(self, text: str) -> str:
        """Scrub user home paths and secret patterns from preview text and diagnostics."""
        from app.core.path_utils import scrub_user_home_paths
        from app.core.text_utils import sanitize_secret_patterns

        return sanitize_secret_patterns(
            scrub_user_home_paths(text),
            replacement="[REDACTED]",
        ).strip()

    def _set_diagnostic_banner(self, message: str, *, is_error: bool = False) -> None:
        """Show or hide the diagnostic banner with scrubbed text."""
        try:
            banner = self.query_one("#preview-diagnostic-banner", Static)
        except QueryError:
            return
        cleaned = self._scrub_preview_string(message) if message else ""
        if not cleaned:
            banner.update("")
            banner.add_class("hidden")
            banner.remove_class("diagnostic-banner-error")
            return
        banner.update(cleaned)
        banner.remove_class("hidden")
        if is_error:
            banner.add_class("diagnostic-banner-error")
        else:
            banner.remove_class("diagnostic-banner-error")

    def _preview_disable_selectors(self) -> tuple[str, ...]:
        """Return controls to disable while extraction preview parsing runs."""
        if self.is_pdf and not self.read_only:
            return ("#btn-preview-save",)
        return ()

    def _compute_sanitized_text(
        self,
        *,
        eff_db: Any,
        eff_base: Any,
    ) -> tuple[str, str, str | None, bool]:
        """Read and scrub extracted document text without touching UI widgets."""
        from app.core.extractor import _read_preview_text_offline

        raw_text, source_kind = _read_preview_text_offline(
            self.file_path,
            settings=self.settings,
            db=eff_db,
            base_dir=eff_base,
        )

        if raw_text and raw_text.startswith("[STATUS:"):
            tag = raw_text[8:-1] if raw_text.endswith("]") else raw_text[8:]
            if tag.upper() == "ENCRYPTED":
                return (
                    "[ENCRYPTED] This document is password-protected. "
                    "Unlock or remove the password to extract and preview its text.",
                    source_kind,
                    tag,
                    True,
                )
            scrubbed_status = self._scrub_preview_string(tag)
            return f"[STATUS: {scrubbed_status}]", source_kind, tag, False

        if not raw_text or not raw_text.strip():
            if source_kind == "missing" and (
                not self.file_path or not os.path.isfile(self.file_path)
            ):
                return (
                    "(File is missing or unreadable on disk.)",
                    source_kind,
                    None,
                    False,
                )
            return (
                "(No extractable text found in document — file may be binary or empty.)",
                source_kind,
                None,
                False,
            )

        scrubbed = self._scrub_preview_string(raw_text)
        if not scrubbed:
            return (
                "(No extractable text found in document — file may be binary or empty.)",
                source_kind,
                None,
                False,
            )

        if len(scrubbed) > self.MAX_PREVIEW_CHARS:
            scrubbed = scrubbed[: self.MAX_PREVIEW_CHARS] + "\n... [Preview truncated]"
        return scrubbed, source_kind, None, False

    def _render_pdf_live_preview_text(self) -> str:
        """Build live per-page scrubbed preview text reflecting the current density threshold."""
        if not self.page_data:
            return self.sanitized_text

        blocks: list[str] = []
        for page in self.page_data:
            idx = page.get("page_index", 1)
            char_count = int(page.get("char_count", 0))
            has_vector = bool(page.get("has_vector", False))
            raw_embedded = str(page.get("embedded_text") or "")
            scrubbed_embedded = self._scrub_preview_string(raw_embedded)
            is_standard = char_count >= self.current_threshold and not has_vector
            if is_standard:
                header = f"[Page {idx} - Standard embedded text]"
            elif self.ocr_ready:
                reason = (
                    "vector graphics detected"
                    if has_vector
                    else f"{char_count} embedded chars < threshold {self.current_threshold}"
                )
                header = f"[Page {idx} - {reason}, flagged for OCR on rescan]"
            else:
                header = (
                    f"[Page {idx} - {char_count} embedded chars, "
                    "OCR skipped because EasyOCR weights are offline]"
                )
            if scrubbed_embedded:
                blocks.append(f"{header}\n{scrubbed_embedded}")
            else:
                blocks.append(f"{header}\n(No embedded text on page {idx}.)")

        rendered = "\n\n".join(blocks)
        if len(rendered) > self.MAX_PREVIEW_CHARS:
            rendered = rendered[: self.MAX_PREVIEW_CHARS] + "\n... [Preview truncated]"
        return rendered

    def _update_preview_text(self) -> None:
        """Refresh the `#preview-extracted-text` widget for the active file and threshold."""
        display_text = (
            self._render_pdf_live_preview_text()
            if (self.is_pdf and self.page_data and not self.is_encrypted)
            else self.sanitized_text
        )
        self.sanitized_text = display_text
        try:
            text_widget = self.query_one("#preview-extracted-text", Static)
            text_widget.update(display_text)
        except QueryError:
            return

    def on_mount(self) -> None:
        """Handle modal mount event and start background extraction preview loading."""
        super().on_mount()
        table = self.query_one("#preview-table", DataTable)
        table.add_columns("Page", "Embedded Chars", "Vector Paths", "Predicted Status")

        eff_db = self.db if self.db is not None else getattr(self.app, "db", None)
        eff_base = (
            self.base_dir
            if self.base_dir is not None
            else getattr(self.app, "base_dir", None)
        )
        self._preview_busy_token = self.set_busy(
            True,
            disable_selectors=self._preview_disable_selectors(),
            loading_selectors=("#preview-table", "#preview-extracted-text"),
            announce_message="",
        )
        self._load_preview_worker(eff_db, eff_base)

    @work(thread=True, exclusive=True)
    def _load_preview_worker(self, eff_db: Any, eff_base: Any) -> None:
        """Parse PDF density and load sanitized document text off the UI thread."""
        from app.core.model_registry import (
            inspect_easyocr_runtime_state,
            inspect_whisper_runtime_state,
        )

        ext = os.path.splitext(self.file_path)[1].lower()
        ocr_state = inspect_easyocr_runtime_state(self.settings)
        ocr_ready = bool(ocr_state.get("ready", False))
        page_data: list[dict[str, Any]] = []
        is_encrypted = False
        extraction_status: str | None = None

        if self.is_pdf:
            import pypdf.errors

            from app.core.extractor_strategies import PdfExtractor

            extractor = PdfExtractor()
            try:
                page_data = extractor.preview_pdf_density(
                    self.file_path, density_threshold=self.current_threshold
                )
            except pypdf.errors.FileNotDecryptedError:
                is_encrypted = True
                extraction_status = "ENCRYPTED"
                page_data = []
            except (OSError, ValueError, RuntimeError):
                page_data = []

        sanitized_text, text_source, text_status, text_encrypted = (
            self._compute_sanitized_text(eff_db=eff_db, eff_base=eff_base)
        )
        if text_status is not None:
            extraction_status = text_status
        if text_encrypted:
            is_encrypted = True

        whisper_state: dict[str, Any] | None = None
        if ext in (".mp3", ".wav", ".m4a"):
            whisper_state = inspect_whisper_runtime_state(self.settings)

        payload: dict[str, Any] = {
            "ext": ext,
            "ocr_state": ocr_state,
            "ocr_ready": ocr_ready,
            "page_data": page_data,
            "is_encrypted": is_encrypted,
            "extraction_status": extraction_status,
            "sanitized_text": sanitized_text,
            "text_source": text_source,
            "whisper_state": whisper_state,
        }
        self.dispatch_to_ui(self._apply_loaded_preview, payload)

    def _apply_loaded_preview(self, payload: dict[str, Any]) -> None:
        """Populate preview widgets on the UI thread after background parsing completes."""
        if not self.is_attached:
            return

        ext = str(payload.get("ext") or "")
        self.ocr_state = dict(payload.get("ocr_state") or {})
        self.ocr_ready = bool(payload.get("ocr_ready", False))
        self.page_data = list(payload.get("page_data") or [])
        self.is_encrypted = bool(payload.get("is_encrypted", False))
        self.extraction_status = payload.get("extraction_status")
        self.sanitized_text = str(payload.get("sanitized_text") or "")
        self.text_source = str(payload.get("text_source") or "missing")
        whisper_state = payload.get("whisper_state")

        token = self._preview_busy_token
        self._preview_busy_token = None
        self.set_busy(
            False,
            disable_selectors=self._preview_disable_selectors(),
            loading_selectors=("#preview-table", "#preview-extracted-text"),
            token=token,
        )

        if self.is_pdf:
            self._update_table()

        if self.is_encrypted or self.extraction_status == "ENCRYPTED":
            self._set_diagnostic_banner(
                "ENCRYPTED: This document is password-protected. "
                "Unlock or remove the password to extract text.",
                is_error=True,
            )
            if self.is_pdf:
                with contextlib.suppress(QueryError):
                    self.query_one("#preview-summary-label", Label).update(
                        "Status: ENCRYPTED (Password-protected PDF — unlock file to inspect pages)"
                    )
        elif self.is_pdf and not self.ocr_ready:
            display_dir = str(self.ocr_state.get("display_dir") or "~/.EasyOCR/model")
            self._set_diagnostic_banner(
                f"WARNING: EasyOCR weights not found in {display_dir}. "
                "Pages below threshold cannot run OCR until provisioned "
                "(see [Ctrl+G] Model Manager).",
                is_error=False,
            )
        elif (
            ext in (".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".webp")
            and not self.ocr_ready
        ):
            self._set_diagnostic_banner(
                f"WARNING: {self.ocr_state.get('detail', 'EasyOCR is offline.')}",
                is_error=False,
            )
        elif (
            ext in (".mp3", ".wav", ".m4a")
            and isinstance(whisper_state, dict)
            and not whisper_state.get("ready")
        ):
            self._set_diagnostic_banner(
                f"WARNING: {whisper_state.get('detail', 'Whisper audio transcription unavailable.')}",
                is_error=False,
            )
        elif self.extraction_status and self.extraction_status.upper().startswith(
            "ERROR"
        ):
            self._set_diagnostic_banner(
                f"WARNING: {self.extraction_status}",
                is_error=True,
            )
        elif "[Truncated:" in self.sanitized_text:
            self._set_diagnostic_banner(
                "WARNING: Document exceeded configured extraction budget and was truncated.",
                is_error=False,
            )

        self._update_preview_text()

        fname = os.path.basename(self.file_path)
        if self.is_encrypted:
            self.announce(f"Opened extraction preview for encrypted file '{fname}'.")
        elif self.is_pdf:
            self.announce(
                f"Opened PDF extraction preview for '{fname}' ({len(self.page_data)} page(s))."
            )
        else:
            self.announce(f"Opened document text preview for '{fname}'.")

    def _update_table(self) -> None:
        """Re-evaluate page extraction decisions and update table display."""
        table = self.query_one("#preview-table", DataTable)
        table.clear(columns=True)
        table.add_columns("Page", "Embedded Chars", "Vector Paths", "Predicted Status")
        std_count = 0
        rast_count = 0

        for page in self.page_data:
            char_count = page["char_count"]
            has_vector = page["has_vector"]
            if char_count >= self.current_threshold and not has_vector:
                status_text = Text("STANDARD", style="bold green")
                std_count += 1
            else:
                badge_label = "RASTERIZED" if self.ocr_ready else "OCR OFFLINE"
                status_text = Text(badge_label, style="bold yellow")
                rast_count += 1

            vector_str = "Yes" if has_vector else "No"
            table.add_row(
                f"Page {page['page_index']}",
                str(char_count),
                vector_str,
                status_text,
            )

        clear_caches = getattr(table, "_clear_caches", None)
        if callable(clear_caches):
            clear_caches()
        setattr(table, "_require_update_dimensions", True)
        table.refresh(layout=True)

        def _refresh_table_after_load() -> None:
            if not self.is_mounted:
                return
            with contextlib.suppress(QueryError):
                dt = self.query_one("#preview-table", DataTable)
                dt_clear = getattr(dt, "_clear_caches", None)
                if callable(dt_clear):
                    dt_clear()
                setattr(dt, "_require_update_dimensions", True)
                dt.refresh(layout=True)

        self.call_after_refresh(_refresh_table_after_load)
        summary_label = self.query_one("#preview-summary-label", Label)
        ocr_label = "Rasterized (OCR)" if self.ocr_ready else "OCR Offline"
        suffix = (
            " (Read-only preview)"
            if self.read_only
            else " (Save & Apply rescans workspace)"
        )
        summary_label.update(
            f"Total Pages: {len(self.page_data)} | Standard: {std_count} | "
            f"{ocr_label}: {rast_count}{suffix}"
        )

    def _format_slider_announcement(self, val: int) -> str:
        """Format contextual screen reader announcement with page status totals."""
        std_count = sum(
            1
            for p in self.page_data
            if p.get("char_count", 0) >= val and not p.get("has_vector", False)
        )
        rast_count = len(self.page_data) - std_count
        offline_suffix = "" if self.ocr_ready else ", OCR offline"
        return (
            f"Density threshold set to {val}: {len(self.page_data)} total pages "
            f"({std_count} standard, {rast_count} rasterized{offline_suffix})"
        )

    @on(DensitySlider.Changed, "#preview-slider-threshold")
    def _on_slider_changed(self, event: DensitySlider.Changed) -> None:
        """Handle slider value changes by updating input, table, and live preview text."""
        if self.current_threshold != event.value:
            self.current_threshold = event.value
            with contextlib.suppress(
                QueryError,
                AppError,
                ScreenError,
                RuntimeError,
                AttributeError,
                TypeError,
            ):
                inp = self.query_one("#preview-input-threshold", Input)
                if inp.value != str(event.value):
                    inp.value = str(event.value)
            self._update_table()
            self._update_preview_text()

    @on(Input.Changed, "#preview-input-threshold")
    def _on_input_changed(self, event: Input.Changed) -> None:
        """Handle input text changes by updating slider, table, and live preview text."""
        try:
            val = int(event.value.strip())
        except (ValueError, TypeError, AttributeError):
            return
        if val >= 0 and self.current_threshold != val:
            self.current_threshold = val
            with contextlib.suppress(
                QueryError,
                AppError,
                ScreenError,
                RuntimeError,
                AttributeError,
                TypeError,
            ):
                slider = self.query_one("#preview-slider-threshold", DensitySlider)
                if slider.value != val and slider.min_value <= val <= slider.max_value:
                    slider.value = val
            with contextlib.suppress(
                QueryError, AppError, ScreenError, RuntimeError, AttributeError
            ):
                self._update_table()
                self._update_preview_text()

    @on(Button.Pressed, "#btn-preview-save")
    def action_save_threshold(self) -> None:
        """Save updated density threshold to settings and dismiss modal."""
        if hasattr(self.settings, "PDF_TEXT_DENSITY_THRESHOLD"):
            self.settings.PDF_TEXT_DENSITY_THRESHOLD = self.current_threshold
        if hasattr(self.settings, "_save"):
            self.settings._save()
        self.announce(f"Saved PDF text density threshold: {self.current_threshold}")
        self.dismiss(self.current_threshold)

    @on(Button.Pressed, "#btn-preview-cancel")
    def action_cancel(self) -> None:
        """Cancel preview dialog and dismiss modal."""
        self.announce(
            "Cancelled PDF extraction preview."
            if self.is_pdf
            else "Closed document extraction preview."
        )
        self.dismiss(None)


class ExportReportModal(ResponsiveModalScreen[tuple[str, str] | None]):
    """Modal dialog for exporting dry-run simulation reports."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-subtitle {
        color: $text-muted;
        margin-bottom: 1;
    }
    Button:focus, Input:focus, Select:focus {
        border: heavy $accent;
        text-style: bold;
    }
    ExportReportModal {
        &.compact .modal-box, &.narrow .modal-box {
            width: 95%;
        }
        &.compact .modal-subtitle {
            margin-bottom: 0;
        }
    }
    """

    def __init__(
        self,
        default_path: str = "./simulation_report.html",
        default_format: str = "html",
        *,
        title: str = "Export Simulation Report",
        format_options: list[tuple[str, str]] | None = None,
    ):
        super().__init__()
        self.default_path = default_path
        self.default_format = default_format
        self.modal_title_text = title
        self.format_options = format_options or [
            ("HTML Report (*.html)", "html"),
            ("JSON Data (*.json)", "json"),
        ]

    def compose(self) -> ComposeResult:
        """Compose export report modal widgets."""
        with ModalBox(classes="modal-box"):
            yield Heading(
                self.modal_title_text,
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Vertical(classes="modal-body"):
                yield Label(
                    "Select output file path and report format:",
                    classes="modal-subtitle",
                )
                inp = Input(
                    value=self.default_path,
                    placeholder=f"Enter output path (e.g. {self.default_path})...",
                    id="input-export-path",
                )
                inp.tooltip = "Enter external path for exported report file"
                yield inp

                fmt_select = Select(
                    self.format_options,
                    value=self.default_format,
                    id="select-export-format",
                    allow_blank=False,
                )
                yield fmt_select

            with Horizontal(classes="button-row"):
                btn_cancel = Button("Cancel", id="btn-cancel", variant="default")
                btn_cancel.tooltip = "Cancel report export action"
                yield btn_cancel
                btn_export = Button("Export Report", id="btn-export", variant="primary")
                btn_export.tooltip = "Export report to disk"
                yield btn_export

    def on_mount(self) -> None:
        """Focus input field on mount and emit accessibility announcement."""
        super().on_mount()
        self.query_one("#input-export-path", Input).focus()
        self.announce(f"Opened {self.modal_title_text.lower()} dialog.")

    @on(Select.Changed, "#select-export-format")
    def _on_format_changed(self, event: Select.Changed) -> None:
        """Update default file extension when user switches export format."""
        new_fmt = str(event.value or "").strip().lower()
        if not new_fmt:
            return
        for inp in self.query("#input-export-path").results(Input):
            curr = inp.value.strip()
            default_stem = str(Path(self.default_path).with_suffix(""))
            if curr and str(Path(curr).with_suffix("")) == default_stem:
                inp.value = f"{default_stem}.{new_fmt}"

    @on(Input.Submitted, "#input-export-path")
    def action_submit_input(self) -> None:
        """Handle input submission event."""
        self.action_export()

    @on(Button.Pressed, "#btn-export")
    def action_export(self) -> None:
        """Confirm report export and dismiss modal with export parameters."""
        path_val = self.query_one("#input-export-path", Input).value.strip()
        if not path_val:
            self.announce("Output path cannot be empty.")
            return
        format_val = self.query_one("#select-export-format", Select).value or "html"
        self.dismiss((path_val, str(format_val)))

    @on(Button.Pressed, "#btn-cancel")
    def action_cancel(self) -> None:
        """Cancel report export modal."""
        self.dismiss(None)


class AuditReportModal(ResponsiveModalScreen[None]):
    """Interactive Modal Screen for Tabular Verification Tree & Multi-Format Audit Export."""

    HELP_URL = f"{TROUBLESHOOTING_URL}#session-recovery"

    BINDINGS = [
        Binding("escape", "cancel", "Close verification dialog", show=True),
        Binding("ctrl+u", "open_quarantine_vault", "Quarantine Vault", show=True),
        Binding("ctrl+r", "retry_selected", "Retry Selected Failed Item", show=True),
        Binding("ctrl+t", "retry_all", "Retry All Failed Items", show=True),
        Binding("ctrl+j", "export_json", "Export JSON Report", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .audit-modal-box {
        width: 95%;
        max-width: 108;
        min-width: 40;
        height: 90%;
        min-height: 20;
    }
    .modal-body {
        height: 1fr;
    }
    .audit-title {
        text-style: bold;
        color: $accent;
        margin-bottom: 0;
    }
    .audit-subtitle {
        color: $text-muted;
        margin-bottom: 1;
    }
    .audit-stats-row {
        width: 100%;
        height: auto;
        margin-bottom: 1;
        layout: grid;
        grid-size: 3;
        grid-columns: 1fr 1fr 1fr;
        grid-rows: auto;
        grid-gutter: 0 1;
    }
    .stat-card {
        width: 100%;
        min-width: 0;
        height: auto;
        padding: 0 1;
        border: solid $secondary;
        background: $surface;
    }
    .stat-pass {
        color: $success;
        border: solid $success;
    }
    .stat-quarantined {
        color: $warning;
        border: solid $warning;
    }
    .stat-fail {
        color: $error;
        border: solid $error;
    }
    .stat-skipped {
        color: $warning;
        border: solid $warning;
    }
    .stat-unverified {
        color: $text-muted;
        border: solid $secondary;
    }
    .dead-letter-banner {
        width: 100%;
        height: auto;
        margin-bottom: 1;
        padding: 0 1;
        border: solid $warning;
        color: $warning;
    }
    .dead-letter-banner.hidden {
        display: none;
    }
    .dead-letter-actions {
        width: 100%;
        height: auto;
        margin-bottom: 1;
        layout: grid;
        grid-size: 2;
        grid-columns: 1fr 1fr;
        grid-gutter: 0 1;
    }
    .dead-letter-actions Button {
        width: 100%;
        min-width: 0;
        height: 1;
        min-height: 1;
        border: none;
        margin: 0;
    }
    .filter-row {
        width: 100%;
        height: auto;
        margin-bottom: 1;
    }
    #audit-search-input {
        width: 1fr;
        margin-right: 1;
    }
    #audit-status-filter {
        width: 26;
    }
    #audit-table, #failed-items-table, #dead-letter-table {
        width: 100%;
        height: auto;
        min-height: 7;
        max-height: 16;
        margin-bottom: 1;
        border: solid $accent;
    }
    #audit-tabs {
        height: auto;
        min-height: 11;
        margin-bottom: 1;
    }
    .button-row {
        layout: grid;
        grid-size: 3;
        grid-columns: 1fr 1fr 1fr;
        grid-gutter: 0 1;
    }
    .button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus, Input:focus, Select:focus, DataTable:focus {
        border: heavy $accent;
        text-style: bold;
    }
    AuditReportModal {
        background: rgba(0, 0, 0, 0.7);
        &.compact .audit-modal-box, &.narrow .audit-modal-box {
            padding: 0 1;
            width: 98%;
            height: 96%;
            max-height: 96%;
        }
        &.compact .audit-subtitle {
            margin-bottom: 0;
        }
        &.compact .audit-stats-row, &.narrow .audit-stats-row {
            margin-bottom: 0;
            layout: grid;
            grid-size: 3;
            grid-columns: 1fr 1fr 1fr;
            grid-gutter: 0 1;
        }
        &.compact .stat-card, &.narrow .stat-card {
            border: none;
            height: 1;
            margin-right: 0;
        }
        &.compact .filter-row {
            margin-bottom: 0;
        }
        &.narrow #audit-status-filter {
            width: 20;
        }
        &.compact #audit-table, &.compact #failed-items-table, &.compact #dead-letter-table {
            margin-bottom: 0;
        }
        &.compact .dead-letter-actions {
            margin-bottom: 0;
        }
        &.compact .dead-letter-actions Button {
            height: 1;
            min-height: 1;
            border: none;
        }
        &.compact #audit-tabs {
            margin-bottom: 0;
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

    def __init__(self, report_data: dict[str, Any], session: Any = None):
        super().__init__()
        self.report_data = report_data or {}
        self.session = session
        self._retry_in_progress: bool = False
        self._dead_letter_reset_in_progress: bool = False
        self.last_exported_diagnostics_path: str | None = None
        self._diagnostics_export_in_flight: bool = False

    def _has_failed_items(self) -> bool:
        """Return True when the report contains failed moves or hash mismatches."""
        if int(self.report_data.get("mismatch_fail_count") or 0) > 0:
            return True
        return bool(self._get_failed_records())

    def _get_dead_letter_records(self) -> list[dict[str, Any]]:
        """Return dead-lettered move records stored in ``report_data``."""
        items = self.report_data.get("dead_letter_items")
        return list(items) if isinstance(items, list) else []

    def _has_dead_letter_items(self) -> bool:
        """Return True when the report contains dead-lettered moves."""
        if int(self.report_data.get("dead_letter_count") or 0) > 0:
            return True
        return bool(self._get_dead_letter_records())

    def _dead_letter_banner_text(self) -> str:
        """Format the dead-letter status banner text guiding users to the Dead-Letter Queue tab."""
        dead_letter_cnt = int(
            self.report_data.get("dead_letter_count")
            or len(self._get_dead_letter_records())
        )
        if dead_letter_cnt <= 0:
            return ""
        return (
            f"Dead-Lettered: {dead_letter_cnt} permanently failed move(s) excluded from automatic retry. "
            "Open the Dead-Letter Queue tab to inspect and reset items for retry."
        )

    def compose(self) -> ComposeResult:
        """Compose verification audit report modal widgets."""
        with ModalBox(classes="audit-modal-box modal-box"):
            yield Heading(
                "Post-Sort File Integrity Verification Audit Report",
                level=1,
                classes="audit-title",
                id="modal-title",
            )
            base_dir_str = self.report_data.get("base_dir", "")
            yield Label(f"Target Directory: {base_dir_str}", classes="audit-subtitle")

            total = self.report_data.get("total_files", 0)
            pass_cnt = self.report_data.get("verified_pass_count", 0)
            quarantined_cnt = self.report_data.get("quarantined_count", 0)
            fail_cnt = self.report_data.get("mismatch_fail_count", 0)
            skip_cnt = self.report_data.get("skipped_count", 0)
            unverified_cnt = self.report_data.get("unverified_count", 0)

            with Vertical(classes="modal-body"):
                with Horizontal(classes="audit-stats-row"):
                    yield Static(f"Total: {total}", classes="stat-card", markup=False)
                    yield Static(
                        f"[PASS]: {pass_cnt}",
                        classes="stat-card stat-pass",
                        markup=False,
                    )
                    yield Static(
                        f"[QUARANTINED]: {quarantined_cnt}",
                        classes="stat-card stat-quarantined",
                        markup=False,
                    )
                    yield Static(
                        f"[FAIL]: {fail_cnt}",
                        classes="stat-card stat-fail",
                        markup=False,
                    )
                    yield Static(
                        f"[SKIPPED]: {skip_cnt}",
                        classes="stat-card stat-skipped",
                        markup=False,
                    )
                    yield Static(
                        f"[UNVERIFIED]: {unverified_cnt}",
                        classes="stat-card stat-unverified",
                        markup=False,
                    )

                dead_letter_banner_text = self._dead_letter_banner_text()
                banner_classes = (
                    "dead-letter-banner"
                    if dead_letter_banner_text
                    else "dead-letter-banner hidden"
                )
                yield Static(
                    dead_letter_banner_text,
                    id="audit-dead-letter-banner",
                    classes=banner_classes,
                    markup=False,
                )

                if self._has_failed_items():
                    initial_tab = "tab-failed-queue"
                elif self._has_dead_letter_items():
                    initial_tab = "tab-dead-letter-queue"
                else:
                    initial_tab = "tab-all-records"
                with TabbedContent(initial=initial_tab, id="audit-tabs"):
                    with TabPane("All Verification Records", id="tab-all-records"):
                        with Horizontal(classes="filter-row"):
                            inp = Input(
                                placeholder="Search by filename or path...",
                                id="audit-search-input",
                            )
                            inp.tooltip = (
                                "Filter verification results by filename or path"
                            )
                            yield inp

                            status_sel = Select(
                                [
                                    (literal_content("All Statuses"), "ALL"),
                                    (
                                        literal_content("Verified Pass [PASS]"),
                                        "VERIFIED_PASS",
                                    ),
                                    (
                                        literal_content("Quarantined [QUARANTINED]"),
                                        "QUARANTINED",
                                    ),
                                    (
                                        literal_content("Mismatch Fail [FAIL]"),
                                        "MISMATCH_FAIL",
                                    ),
                                    (
                                        literal_content("Move Fail [MOVE FAIL]"),
                                        "MOVE_FAIL",
                                    ),
                                    (literal_content("Skipped [SKIPPED]"), "SKIPPED"),
                                    (
                                        literal_content("Unverified [UNVERIFIED]"),
                                        "UNVERIFIED",
                                    ),
                                ],
                                value="ALL",
                                id="audit-status-filter",
                                allow_blank=False,
                            )
                            status_sel.tooltip = "Filter results by verification status"
                            yield status_sel

                        table = DataTable(id="audit-table")
                        table.cursor_type = "row"
                        table.tooltip = "Audit report tabular verification tree"
                        yield table

                    with TabPane("Failed Items Queue", id="tab-failed-queue"):
                        failed_table = DataTable(id="failed-items-table")
                        failed_table.cursor_type = "row"
                        failed_table.tooltip = "Dedicated Failed Items queue table"
                        yield failed_table

                    with TabPane("Dead-Letter Queue", id="tab-dead-letter-queue"):
                        with Horizontal(classes="dead-letter-actions"):
                            btn_reset_dl_sel = Button(
                                "Reset Selected",
                                id="btn-reset-dead-letter-selected",
                                variant="warning",
                            )
                            btn_reset_dl_sel.tooltip = "Clear dead-letter state for the selected item so it can be retried"
                            yield btn_reset_dl_sel

                            btn_reset_dl_all = Button(
                                "Reset All Dead-Letter",
                                id="btn-reset-dead-letter-all",
                                variant="error",
                            )
                            btn_reset_dl_all.tooltip = "Clear dead-letter state for all dead-lettered items so they can be retried"
                            yield btn_reset_dl_all

                        dead_letter_table = DataTable(id="dead-letter-table")
                        dead_letter_table.cursor_type = "row"
                        dead_letter_table.tooltip = (
                            "Dead-lettered failed moves excluded from automatic retry"
                        )
                        yield dead_letter_table

            btn_close = Button("Close", id="btn-close", variant="default")
            btn_close.tooltip = "Close verification audit report dialog"

            btn_help = Button("Help", id="btn-help", variant="default")
            btn_help.tooltip = "Open offline troubleshooting guide [? / F1]"

            btn_vault = Button(
                "Quarantine Vault",
                id="btn-open-quarantine-vault",
                variant="warning",
            )
            btn_vault.tooltip = (
                "Open the Quarantine Vault to review or release held files [Ctrl+U]"
            )

            btn_retry_sel = Button(
                "Retry Selected", id="btn-retry-selected", variant="warning"
            )
            btn_retry_sel.tooltip = (
                "Re-attempt file move operation for selected failed item"
            )

            btn_retry_all = Button("Retry All", id="btn-retry-all", variant="error")
            btn_retry_all.tooltip = (
                "Re-attempt file move operations for all failed items in queue"
            )

            btn_diag = Button(
                "Export Diagnostics",
                id="btn-export-diagnostics",
                variant="warning",
            )
            btn_diag.tooltip = (
                "Export scrubbed diagnostic log report with failure summary"
            )

            btn_csv = Button("Export CSV", id="btn-export-csv", variant="success")
            btn_csv.tooltip = "Export audit report to an external CSV file"

            btn_json = Button("Export JSON", id="btn-export-json", variant="primary")
            btn_json.tooltip = "Export audit report to an external JSON file"

            yield ModalActionBar(
                left=[btn_close, btn_help],
                center=[btn_vault, btn_retry_sel, btn_retry_all],
                right=[btn_diag, btn_csv, btn_json],
                grid=True,
            )

    def on_mount(self) -> None:
        """Initialize table rows, accessibility announcement, and initial focus."""
        super().on_mount()
        self._populate_table()
        total = self.report_data.get("total_files", 0)
        pass_cnt = self.report_data.get("verified_pass_count", 0)
        quarantined_cnt = self.report_data.get("quarantined_count", 0)
        fail_cnt = self.report_data.get("mismatch_fail_count", 0)
        skip_cnt = self.report_data.get("skipped_count", 0)
        unverified_cnt = self.report_data.get("unverified_count", 0)
        dead_letter_cnt = int(
            self.report_data.get("dead_letter_count")
            or len(self._get_dead_letter_records())
        )
        if self._has_failed_items():
            self.query_one("#failed-items-table", DataTable).focus()
        elif self._has_dead_letter_items():
            self.query_one("#dead-letter-table", DataTable).focus()
        else:
            self.query_one("#audit-search-input", Input).focus()
        dead_letter_suffix = (
            f" {dead_letter_cnt} dead-lettered." if dead_letter_cnt > 0 else ""
        )
        self.announce(
            f"Opened Audit Verification Report dialog. {total} total files: "
            f"{pass_cnt} passed, {quarantined_cnt} quarantined, {fail_cnt} failed, "
            f"{skip_cnt} skipped, {unverified_cnt} unverified.{dead_letter_suffix}"
        )

    def _populate_table(
        self, search_query: str = "", status_filter: str = "ALL"
    ) -> None:
        """Populate DataTable with verification records matching filter criteria."""
        table = self.query_one("#audit-table", DataTable)
        table.clear(columns=True)
        table.add_columns(
            "Status",
            "Filename",
            "Pre-Sort SHA-256",
            "Post-Sort SHA-256",
            "Destination Path",
        )

        query = search_query.strip().lower()
        records = self.report_data.get("records", [])
        self._audit_row_records: dict[str, dict[str, Any]] = {}

        for idx, rec in enumerate(records):
            status = rec.get("status", "")
            filename = rec.get("filename", "")
            rel_dst = rec.get("relative_destination", "") or rec.get(
                "destination_path", ""
            )
            pre_h = rec.get("pre_hash", "") or ""
            post_h = rec.get("post_hash", "") or ""

            if status_filter != "ALL" and status != status_filter:
                continue

            if query:
                match_fn = query in filename.lower()
                match_src = query in rec.get("relative_source", "").lower()
                match_dst = query in rel_dst.lower()
                match_hash = query in pre_h.lower() or query in post_h.lower()
                if not (match_fn or match_src or match_dst or match_hash):
                    continue

            badge = rec.get("status_badge", f"[{status}]")
            pre_trunc = (pre_h[:12] + "...") if len(pre_h) > 12 else (pre_h or "N/A")
            post_trunc = (
                (post_h[:12] + "...") if len(post_h) > 12 else (post_h or "N/A")
            )

            row_key = f"rec-{idx}"
            self._audit_row_records[row_key] = rec
            table.add_row(badge, filename, pre_trunc, post_trunc, rel_dst, key=row_key)

        self._populate_failed_table()
        self._populate_dead_letter_table()

    def _populate_dead_letter_table(self) -> None:
        """Populate dedicated Dead-Letter Queue table with permanently failed moves."""
        table = self.query_one("#dead-letter-table", DataTable)
        table.clear(columns=True)
        table.add_columns(
            "Filename",
            "Category",
            "Retries",
            "Error & Remediation",
            "Source Path",
            "Destination Path",
        )

        dead_letter_records = self._get_dead_letter_records()
        self._dead_letter_row_records: dict[str, dict[str, Any]] = {}

        for idx, rec in enumerate(dead_letter_records):
            fn = rec.get("filename", "")
            category = (
                rec.get("failure_category")
                or rec.get("failure_code")
                or "Dead-Lettered"
            )
            retries = str(int(rec.get("retry_count") or 0))
            err = rec.get("error") or rec.get("error_description") or "Operation failed"
            remediation = str(rec.get("remediation") or "").strip()
            detail = f"{err} — Next: {remediation}" if remediation else err
            src = rec.get("relative_source") or rec.get("source_path", "")
            dst = rec.get("relative_destination") or rec.get("destination_path", "")
            row_key = f"dl-{idx}"
            self._dead_letter_row_records[row_key] = rec
            table.add_row(fn, str(category), retries, detail, src, dst, key=row_key)

        self._update_dead_letter_controls()

    def _update_dead_letter_controls(self) -> None:
        """Enable or disable Dead-Letter reset buttons based on queue contents and busy state."""
        disabled = (
            not self._get_dead_letter_records()
            or self._dead_letter_reset_in_progress
            or self._retry_in_progress
        )
        for btn_id in (
            "#btn-reset-dead-letter-selected",
            "#btn-reset-dead-letter-all",
        ):
            with contextlib.suppress(QueryError, AppError, ScreenError):
                self.query_one(btn_id, Button).disabled = disabled

    def _update_dead_letter_banner(self) -> None:
        """Update dead-letter banner visibility and text from current report data."""
        banner_text = self._dead_letter_banner_text()
        with contextlib.suppress(QueryError, AppError, ScreenError):
            banner = self.query_one("#audit-dead-letter-banner", Static)
            banner.update(banner_text)
            if banner_text:
                banner.remove_class("hidden")
            else:
                banner.add_class("hidden")

    def _populate_failed_table(self) -> None:
        """Populate dedicated Failed Items queue table with failure categories, retries, and remediation."""
        table = self.query_one("#failed-items-table", DataTable)
        table.clear(columns=True)
        table.add_columns(
            "Filename",
            "Category",
            "Retries",
            "Error & Remediation",
            "Source Path",
            "Destination Path",
        )

        failed_records = self._get_failed_records()
        self._failed_row_records: dict[str, dict[str, Any]] = {}

        for idx, rec in enumerate(failed_records):
            fn = rec.get("filename", "")
            category = (
                rec.get("failure_category")
                or rec.get("failure_code")
                or rec.get("status_badge", rec.get("status", ""))
            )
            retries = str(int(rec.get("retry_count") or 0))
            err = rec.get("error") or rec.get("error_description") or "Operation failed"
            remediation = str(rec.get("remediation") or "").strip()
            detail = f"{err} — Next: {remediation}" if remediation else err
            src = rec.get("relative_source") or rec.get("source_path", "")
            dst = rec.get("relative_destination") or rec.get("destination_path", "")
            row_key = f"failed-{idx}"
            self._failed_row_records[row_key] = rec
            table.add_row(fn, str(category), retries, detail, src, dst, key=row_key)

    def _get_failed_records(self) -> list[dict[str, Any]]:
        """Get list of failed item records from report data."""
        failed = self.report_data.get("failed_items", [])
        if not failed:
            records = self.report_data.get("records", [])
            failed = [
                r
                for r in records
                if r.get("status") in ("MISMATCH_FAIL", "MOVE_FAIL") or r.get("error")
            ]
        return failed

    @on(Input.Changed, "#audit-search-input")
    def on_search_changed(self, event: Input.Changed) -> None:
        """Handle search input filter update."""
        status_val = self.query_one("#audit-status-filter", Select).value
        self._populate_table(search_query=event.value, status_filter=str(status_val))

    @on(Select.Changed, "#audit-status-filter")
    def on_status_changed(self, event: Select.Changed) -> None:
        """Handle status filter dropdown update."""
        search_val = self.query_one("#audit-search-input", Input).value
        self._populate_table(search_query=search_val, status_filter=str(event.value))

    def _resolve_active_row_record(
        self, table: DataTable, row_map: dict[str, dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Resolve the record bound to ``table.cursor_row`` via its Textual row key."""
        if table.cursor_row is None or table.row_count <= 0:
            return None
        if not (0 <= table.cursor_row < table.row_count):
            return None
        try:
            row_key_obj, _ = table.coordinate_to_cell_key(
                Coordinate(table.cursor_row, 0)
            )
            key_str = str(row_key_obj.value)
            return row_map.get(key_str)
        except (
            KeyError,
            ValueError,
            LookupError,
            TypeError,
            AppError,
            ScreenError,
            QueryError,
        ):
            return None

    def action_retry_selected(self) -> None:
        """Retry move operation for selected failed item on the active tab."""
        active_tab = "tab-all-records"
        with contextlib.suppress(QueryError):
            active_tab = str(
                self.query_one("#audit-tabs", TabbedContent).active or "tab-all-records"
            )

        selected_record: dict[str, Any] | None = None
        if active_tab == "tab-dead-letter-queue":
            msg = "Dead-lettered items must be reset before retrying."
            self.announce(msg)
            self.notify(msg, severity="warning")
            return
        if active_tab == "tab-failed-queue":
            failed_table = self.query_one("#failed-items-table", DataTable)
            selected_record = self._resolve_active_row_record(
                failed_table, getattr(self, "_failed_row_records", {})
            )
        else:
            audit_table = self.query_one("#audit-table", DataTable)
            rec = self._resolve_active_row_record(
                audit_table, getattr(self, "_audit_row_records", {})
            )
            if rec and (
                rec.get("status") in ("MISMATCH_FAIL", "MOVE_FAIL") or rec.get("error")
            ):
                selected_record = rec

        if not selected_record:
            msg = "No failed item selected to retry."
            self.announce(msg)
            self.notify(msg, severity="warning")
            return

        self._execute_retry([selected_record])

    def action_retry_all(self) -> None:
        """Retry move operations for all failed items in queue."""
        failed_records = self._get_failed_records()
        if not failed_records:
            msg = "No failed items to retry."
            self.announce(msg)
            self.notify(msg, severity="warning")
            return

        self._execute_retry(failed_records)

    def _set_retry_controls_disabled(self, disabled: bool) -> None:
        """Toggle retry controls while an asynchronous retry worker is running."""
        for btn_id in ("#btn-retry-selected", "#btn-retry-all"):
            with contextlib.suppress(QueryError, AppError, ScreenError):
                self.query_one(btn_id, Button).disabled = disabled

    def _execute_retry(self, items_to_retry: list[dict[str, Any]]) -> None:
        """Disable retry controls and launch background worker for failed-move retries."""
        if self._retry_in_progress or not items_to_retry:
            return
        self._retry_in_progress = True
        self._set_retry_controls_disabled(True)
        self._run_retry_worker(list(items_to_retry))

    @work(thread=True, exclusive=True, group="audit_retry")
    def _run_retry_worker(self, items_to_retry: list[dict[str, Any]]) -> None:
        """Execute mover retry for selected failed items off the UI thread."""
        from app.config import AppSettings
        from app.core.audit_reporter import generate_audit_report
        from app.core.path_utils import scrub_user_home_paths
        from app.core.session import AppSession

        base_dir = str(self.report_data.get("base_dir") or "")
        report_session_id = self.report_data.get("session_id")
        app_ref: Any = getattr(self, "app", None)
        app_base_dir = str(getattr(app_ref, "base_dir", None) or "")
        default_base = base_dir or app_base_dir or "."

        active_session: Any = None
        for cand in (self.session, getattr(app_ref, "app_session", None)):
            if (
                cand is not None
                and not getattr(cand, "_closed", False)
                and callable(getattr(cand, "retry_failed_moves", None))
            ):
                active_session = cand
                break

        def _norm_abs(raw_path: str, ref_base: str) -> str:
            return os.path.normcase(
                os.path.normpath(
                    os.path.abspath(
                        os.path.join(ref_base, raw_path)
                        if (ref_base and not os.path.isabs(raw_path))
                        else raw_path
                    )
                )
            )

        grouped: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
        for item in items_to_retry:
            item_base = str(item.get("base_dir") or "").strip() or default_base
            raw_sid = item.get("session_id") or report_session_id
            item_sid = (
                str(raw_sid).strip()
                if isinstance(raw_sid, str) and raw_sid.strip()
                else None
            )
            grouped.setdefault((item_base, item_sid), []).append(item)

        retried_map: dict[str, dict[str, Any]] = {}
        effective_session_id = report_session_id
        passed_delta = 0
        error_msg: str | None = None

        try:
            settings = getattr(app_ref, "settings", None) or AppSettings()
            active_session_base = (
                os.path.normcase(
                    os.path.abspath(str(getattr(active_session, "base_dir", "") or ""))
                )
                if active_session is not None
                and getattr(active_session, "base_dir", None)
                else ""
            )
            for (group_base, group_sid), group_items in grouped.items():
                group_base_norm = (
                    os.path.normcase(os.path.abspath(group_base)) if group_base else ""
                )
                use_active = active_session is not None and (
                    not active_session_base
                    or not group_base_norm
                    or active_session_base == group_base_norm
                )
                if use_active:
                    retry_res = active_session.retry_failed_moves(
                        group_items, session_id=group_sid
                    )
                else:
                    temp_session = AppSession(settings, group_base)
                    try:
                        retry_res = temp_session.retry_failed_moves(
                            group_items, session_id=group_sid
                        )
                    finally:
                        temp_session.close()

                new_audit = retry_res.get("audit_report", {})
                passed_delta += int(new_audit.get("verified_pass_count") or 0)
                if effective_session_id is None:
                    effective_session_id = (
                        retry_res.get("session_id")
                        or new_audit.get("session_id")
                        or group_sid
                    )
                for r in new_audit.get("records", []):
                    raw_src = r.get("source_path")
                    if isinstance(raw_src, str) and raw_src:
                        rec_copy = dict(r)
                        if group_sid and not rec_copy.get("session_id"):
                            rec_copy["session_id"] = group_sid
                        if group_base and not rec_copy.get("base_dir"):
                            rec_copy["base_dir"] = group_base
                        retried_map[raw_src] = rec_copy
                        retried_map[_norm_abs(raw_src, group_base)] = rec_copy
                        if base_dir and base_dir != group_base:
                            retried_map[_norm_abs(raw_src, base_dir)] = rec_copy

            records = list(self.report_data.get("records", []))
            for idx, rec in enumerate(records):
                src = rec.get("source_path")
                if isinstance(src, str) and src:
                    if src in retried_map:
                        records[idx] = retried_map[src]
                        continue
                    rec_base = str(rec.get("base_dir") or "").strip() or base_dir
                    norm_rec_src = _norm_abs(src, rec_base)
                    if norm_rec_src in retried_map:
                        records[idx] = retried_map[norm_rec_src]

            updated_report = generate_audit_report(
                base_dir, records, session_id=effective_session_id
            )
            if self.report_data.get("persisted_ledger"):
                updated_report["persisted_ledger"] = True
            if "dead_letter_items" in self.report_data:
                dl_items = self._get_dead_letter_records()
                updated_report["dead_letter_items"] = dl_items
                updated_report["dead_letter_count"] = len(dl_items)
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            logger.error("Failed retrying audit items: %s", exc)
            updated_report = None
            error_msg = scrub_user_home_paths(str(exc) or type(exc).__name__)

        call_from_thread = getattr(app_ref, "call_from_thread", None)
        if callable(call_from_thread):
            with contextlib.suppress(AppError, ScreenError, RuntimeError, LookupError):
                call_from_thread(
                    self._apply_retry_result,
                    len(items_to_retry),
                    updated_report,
                    passed_delta,
                    error_msg,
                )

    def _apply_retry_result(
        self,
        retried_count: int,
        updated_report: dict[str, Any] | None,
        passed_delta: int,
        error_msg: str | None,
    ) -> None:
        """Apply background retry results and re-enable controls on the UI thread."""
        self._retry_in_progress = False
        self._set_retry_controls_disabled(False)
        if not self.is_mounted:
            return

        if error_msg is not None or updated_report is None:
            msg = f"Retry failed: {error_msg or 'Unknown error'}"
            self.announce(msg)
            self.notify(msg, severity="error")
            return

        self.report_data = updated_report
        self._populate_table()
        self._update_stats_cards()
        self._update_dead_letter_banner()

        app_ref: Any = getattr(self, "app", None)
        if (
            passed_delta > 0
            and app_ref is not None
            and getattr(app_ref, "source_dirs", None)
            and callable(getattr(app_ref, "_start_scan", None))
        ):
            try:
                app_ref._start_scan()
            except (
                AppError,
                ScreenError,
                QueryError,
                WorkerError,
                OSError,
                RuntimeError,
                LookupError,
                TypeError,
                ValueError,
            ) as exc:
                logger.debug("Skipping post-retry scan refresh: %s", exc)

        pass_cnt = self.report_data.get("verified_pass_count", 0)
        fail_cnt = self.report_data.get("mismatch_fail_count", 0)
        msg = f"Retried {retried_count} item(s). Overall status: {pass_cnt} passed, {fail_cnt} failed."
        self.announce(msg)
        self.notify(msg, severity="information")

    def _update_stats_cards(self) -> None:
        """Update stat card labels with current metrics."""
        total = self.report_data.get("total_files", 0)
        pass_cnt = self.report_data.get("verified_pass_count", 0)
        quarantined_cnt = self.report_data.get("quarantined_count", 0)
        fail_cnt = self.report_data.get("mismatch_fail_count", 0)
        skip_cnt = self.report_data.get("skipped_count", 0)
        unverified_cnt = self.report_data.get("unverified_count", 0)

        with contextlib.suppress(
            QueryError, AppError, ScreenError, RuntimeError, AttributeError
        ):
            cards = list(self.query(".stat-card").results(Static))
            if len(cards) >= 6:
                cards[0].update(f"Total: {total}")
                cards[1].update(f"[PASS]: {pass_cnt}")
                cards[2].update(f"[QUARANTINED]: {quarantined_cnt}")
                cards[3].update(f"[FAIL]: {fail_cnt}")
                cards[4].update(f"[SKIPPED]: {skip_cnt}")
                cards[5].update(f"[UNVERIFIED]: {unverified_cnt}")

    @on(Button.Pressed, "#btn-retry-selected")
    def on_btn_retry_selected(self) -> None:
        """Handle Retry Selected button press."""
        self.action_retry_selected()

    @on(Button.Pressed, "#btn-retry-all")
    def on_btn_retry_all(self) -> None:
        """Handle Retry All button press."""
        self.action_retry_all()

    def action_reset_dead_letter_selected(self) -> None:
        """Reset dead-letter state for the highlighted item in the Dead-Letter Queue."""
        dead_letter_table = self.query_one("#dead-letter-table", DataTable)
        selected_record = self._resolve_active_row_record(
            dead_letter_table, getattr(self, "_dead_letter_row_records", {})
        )
        if not selected_record:
            msg = "No dead-lettered item selected to reset."
            self.announce(msg)
            self.notify(msg, severity="warning")
            return

        self._execute_dead_letter_reset([selected_record])

    def action_reset_dead_letter_all(self) -> None:
        """Reset dead-letter state for all items in the Dead-Letter Queue."""
        dead_letter_records = self._get_dead_letter_records()
        if not dead_letter_records:
            msg = "No dead-lettered items to reset."
            self.announce(msg)
            self.notify(msg, severity="warning")
            return

        self._execute_dead_letter_reset(dead_letter_records)

    def _execute_dead_letter_reset(self, items_to_reset: list[dict[str, Any]]) -> None:
        """Guard controls with busy state and launch background dead-letter reset worker."""
        if (
            self._dead_letter_reset_in_progress
            or self._retry_in_progress
            or not items_to_reset
        ):
            return
        self._dead_letter_reset_in_progress = True
        busy_token = self.set_busy(
            True,
            message=f"Resetting {len(items_to_reset)} dead-lettered move(s)...",
            disable_selectors=(
                "#btn-reset-dead-letter-selected",
                "#btn-reset-dead-letter-all",
                "#btn-retry-selected",
                "#btn-retry-all",
            ),
            loading_selectors=("#dead-letter-table",),
        )
        self._run_dead_letter_reset_worker(list(items_to_reset), busy_token)

    @work(thread=True, exclusive=True, group="audit_dead_letter_reset")
    def _run_dead_letter_reset_worker(
        self,
        items_to_reset: list[dict[str, Any]],
        busy_token: dict[str, Any] | None,
    ) -> None:
        """Clear dead-letter state via AppSession and rebuild the audit report off the UI thread."""
        from app.config import AppSettings
        from app.core.audit_reporter import (
            MOVE_FAIL,
            build_persisted_failed_audit_report,
            generate_audit_report,
        )
        from app.core.db_conn import DB_ERRORS
        from app.core.path_utils import scrub_user_home_paths
        from app.core.session import AppSession

        base_dir = str(self.report_data.get("base_dir") or "")
        report_session_id = self.report_data.get("session_id")
        app_ref: Any = getattr(self, "app", None)
        app_base_dir = str(getattr(app_ref, "base_dir", None) or "")
        default_base = base_dir or app_base_dir or "."

        active_session: Any = None
        for cand in (self.session, getattr(app_ref, "app_session", None)):
            if (
                cand is not None
                and not getattr(cand, "_closed", False)
                and callable(getattr(cand, "reset_dead_letter_entries", None))
            ):
                active_session = cand
                break

        entry_ids = [
            str(item.get("entry_id") or "").strip()
            for item in items_to_reset
            if str(item.get("entry_id") or "").strip()
        ]
        target_sid = report_session_id if not entry_ids else None

        reset_count = 0
        updated_report: dict[str, Any] | None = None
        error_msg: str | None = None

        try:
            temp_session: AppSession | None = None
            target_session = active_session
            if target_session is None:
                settings = getattr(app_ref, "settings", None) or AppSettings()
                temp_session = AppSession(settings, default_base)
                target_session = temp_session

            try:
                reset_count = int(
                    target_session.reset_dead_letter_entries(
                        session_id=target_sid,
                        entry_ids=entry_ids if entry_ids else None,
                    )
                )
                active_ledger = getattr(
                    getattr(target_session, "history_manager", None), "moves", None
                )
                if active_ledger is not None:
                    updated_report = build_persisted_failed_audit_report(
                        base_dir=base_dir,
                        ledger=active_ledger,
                        session_id=report_session_id,
                    )
            finally:
                if temp_session is not None:
                    temp_session.close()

            if updated_report is None:
                reset_eids = set(entry_ids)
                remaining_dl: list[dict[str, Any]] = []
                moved_to_failed: list[dict[str, Any]] = []
                for item in self._get_dead_letter_records():
                    eid = str(item.get("entry_id") or "").strip()
                    matched = (
                        (eid in reset_eids) if reset_eids else (item in items_to_reset)
                    )
                    if matched:
                        rec_copy = dict(item)
                        rec_copy["status"] = MOVE_FAIL
                        rec_copy["retry_count"] = 0
                        rec_copy["dead_lettered_at"] = None
                        rec_copy["is_dead_letter"] = False
                        moved_to_failed.append(rec_copy)
                    else:
                        remaining_dl.append(item)
                records = list(self.report_data.get("records", [])) + moved_to_failed
                updated_report = generate_audit_report(
                    base_dir, records, session_id=report_session_id
                )
                if self.report_data.get("persisted_ledger"):
                    updated_report["persisted_ledger"] = True
                updated_report["dead_letter_items"] = remaining_dl
                updated_report["dead_letter_count"] = len(remaining_dl)
        except (OSError, RuntimeError, ValueError, TypeError, *DB_ERRORS) as exc:
            logger.error("Failed resetting dead-lettered audit items: %s", exc)
            updated_report = None
            error_msg = scrub_user_home_paths(str(exc) or type(exc).__name__)

        self.dispatch_to_ui(
            self._apply_dead_letter_reset_result,
            reset_count,
            updated_report,
            error_msg,
            busy_token,
        )

    def _apply_dead_letter_reset_result(
        self,
        reset_count: int,
        updated_report: dict[str, Any] | None,
        error_msg: str | None,
        busy_token: dict[str, Any] | None,
    ) -> None:
        """Apply dead-letter reset results and restore controls on the UI thread."""
        self._dead_letter_reset_in_progress = False
        self.set_busy(False, token=busy_token)
        if not self.is_mounted:
            return

        if error_msg is not None or updated_report is None:
            msg = f"Failed to reset dead-lettered items: {error_msg or 'Unknown error'}"
            self.announce(msg, priority="assertive")
            self.notify(msg, severity="error")
            self._update_dead_letter_controls()
            return

        self.report_data = updated_report
        self._populate_table()
        self._update_stats_cards()
        self._update_dead_letter_banner()

        if (
            reset_count > 0
            and not self._has_dead_letter_items()
            and self._has_failed_items()
        ):
            with contextlib.suppress(QueryError, AppError, ScreenError):
                self.query_one("#audit-tabs", TabbedContent).active = "tab-failed-queue"

        if reset_count > 0:
            msg = (
                f"Reset {reset_count} dead-lettered move(s) for retry. "
                "Items are now available in the Failed Items Queue."
            )
            self.announce(msg)
            self.notify(msg, severity="information")
        else:
            msg = "No dead-lettered moves were reset."
            self.announce(msg)
            self.notify(msg, severity="warning")

    @on(Button.Pressed, "#btn-reset-dead-letter-selected")
    def on_btn_reset_dead_letter_selected(self) -> None:
        """Handle Reset Selected dead-letter button press."""
        self.action_reset_dead_letter_selected()

    @on(Button.Pressed, "#btn-reset-dead-letter-all")
    def on_btn_reset_dead_letter_all(self) -> None:
        """Handle Reset All Dead-Letter button press."""
        self.action_reset_dead_letter_all()

    def action_export_json(self) -> None:
        """Export audit report to JSON format."""
        self._export_report("json")

    def action_export_csv(self) -> None:
        """Export audit report to CSV format."""
        self._export_report("csv")

    def _perform_export_report(self, out_path: str, fmt: str) -> None:
        """Write audit report to ``out_path`` while guarding against sorted-folder writes."""
        base_dir = self.report_data.get("base_dir") or getattr(
            getattr(self, "app", None), "base_dir", None
        )
        effective_base = str(base_dir) if base_dir else None

        try:
            from app.core.audit_reporter import export_audit_report

            final_path = export_audit_report(
                self.report_data,
                out_path,
                format_type=fmt,
                base_dir=effective_base,
            )
            msg = f"Audit report successfully exported to {final_path}"
            self.announce(msg)
            self.notify(msg, severity="information")
        except (SortifyBaseError, OSError, ValueError, TypeError, RuntimeError) as err:
            err_msg = f"Failed to export audit report: {err}"
            logger.error(err_msg)
            self.announce(err_msg)
            self.notify(err_msg, severity="error")

    def _export_report(self, fmt: str) -> None:
        """Prompt for an external export path defaulting to ``<app_dir>/exports``."""
        from app.config import get_app_dir

        clean_fmt = (fmt or "json").strip().lower()
        default_out = str(Path(get_app_dir()) / "exports" / f"audit_report.{clean_fmt}")

        def handle_export_prompt(result: tuple[str, str] | None) -> None:
            if not result:
                return
            chosen_path, chosen_fmt = result
            self._perform_export_report(chosen_path, chosen_fmt or clean_fmt)

        app_ref = getattr(self, "app", None)
        if app_ref is not None and hasattr(app_ref, "push_screen"):
            app_ref.push_screen(
                ExportReportModal(
                    default_path=default_out,
                    default_format=clean_fmt,
                    title="Export Audit Verification Report",
                    format_options=[
                        ("JSON Report (*.json)", "json"),
                        ("CSV Report (*.csv)", "csv"),
                    ],
                ),
                handle_export_prompt,
            )
        else:
            self._perform_export_report(default_out, clean_fmt)

    def action_cancel(self) -> None:
        """Cancel dialog and dismiss modal."""
        self.announce("Closed verification report dialog.")
        self.dismiss()

    @on(Button.Pressed, "#btn-export-json")
    def on_btn_export_json(self) -> None:
        """Handle JSON export button press."""
        self.action_export_json()

    @on(Button.Pressed, "#btn-export-csv")
    def on_btn_export_csv(self) -> None:
        """Handle CSV export button press."""
        self.action_export_csv()

    def action_open_quarantine_vault(self) -> None:
        """Close the audit report dialog and open the Quarantine Vault."""
        app_ref = getattr(self, "app", None)
        self.dismiss()
        if app_ref is not None and callable(
            getattr(app_ref, "action_open_quarantine_vault", None)
        ):
            app_ref.action_open_quarantine_vault()

    @on(Button.Pressed, "#btn-open-quarantine-vault")
    def on_btn_open_quarantine_vault(self) -> None:
        """Handle Quarantine Vault button press."""
        self.action_open_quarantine_vault()

    async def action_export_diagnostics(self) -> str | None:
        """Export scrubbed diagnostic log report containing audit failure context."""
        if getattr(self, "_diagnostics_export_in_flight", False):
            return None
        self._diagnostics_export_in_flight = True
        try:
            from app.core.diagnostics import export_scrubbed_diagnostics

            app_obj = self._resolve_app_instance()
            settings_obj = getattr(app_obj, "settings", None) or getattr(
                self.session, "settings", None
            )
            failed_records = self._get_failed_records()
            move_fail_count = sum(
                1
                for rec in failed_records
                if str(rec.get("status", "")).upper() == "MOVE_FAIL"
            )
            audit_failure_counts: dict[str, int] = {
                "total_files": int(self.report_data.get("total_files") or 0),
                "verified_pass_count": int(
                    self.report_data.get("verified_pass_count") or 0
                ),
                "quarantined_count": int(
                    self.report_data.get("quarantined_count") or 0
                ),
                "mismatch_fail_count": int(
                    self.report_data.get("mismatch_fail_count") or 0
                ),
                "move_fail_count": move_fail_count,
                "skipped_count": int(self.report_data.get("skipped_count") or 0),
                "unverified_count": int(self.report_data.get("unverified_count") or 0),
                "failed_records_count": len(failed_records),
            }

            if failed_records:
                sample_errors: list[str] = []
                for rec in failed_records[:5]:
                    raw_name = (
                        rec.get("filename") or rec.get("source_path") or "unknown"
                    )
                    name = Path(str(raw_name)).name
                    status = str(rec.get("status") or "FAIL")
                    reason = str(rec.get("error") or rec.get("reason") or status)
                    sample_errors.append(f"{name} ({status}): {reason}")
                error_summary = (
                    f"{len(failed_records)} failed verification/move item(s): "
                    + "; ".join(sample_errors)
                )
            else:
                error_summary = "No failed verification or move items recorded."

            extra_context: dict[str, Any] = {}
            if self.report_data.get("session_id"):
                extra_context["session_id"] = str(self.report_data["session_id"])
            if self.report_data.get("base_dir"):
                extra_context["base_dir"] = str(self.report_data["base_dir"])

            result = await asyncio.to_thread(
                export_scrubbed_diagnostics,
                settings=settings_obj,
                report_title="Sortify Audit Diagnostic Report",
                event_title="Post-Sort Verification Audit",
                error_summary=error_summary,
                audit_failure_counts=audit_failure_counts,
                extra_context=extra_context or None,
            )
        except OSError as exc:
            err_msg = f"Failed to export diagnostics: {exc}"
            self.notify(err_msg, severity="error")
            self.announce(err_msg, priority="assertive")
            return None
        finally:
            self._diagnostics_export_in_flight = False
        self.last_exported_diagnostics_path = result.output_path
        msg = f"Exported scrubbed diagnostics: {result.output_path}"
        self.notify(msg, severity="information")
        self.announce(msg)
        return result.output_path

    @on(Button.Pressed, "#btn-export-diagnostics")
    async def on_btn_export_diagnostics(self) -> None:
        """Handle Export Diagnostics button press."""
        await self.action_export_diagnostics()

    @on(Button.Pressed, "#btn-close")
    def on_btn_close(self) -> None:
        """Handle Close button press."""
        self.action_cancel()
