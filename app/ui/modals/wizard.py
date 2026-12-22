"""First-run onboarding wizard."""

import contextlib
import logging
import os
from typing import Any

from textual import events, on
from textual.app import ComposeResult, ScreenStackError
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches, QueryError
from textual.dom import NoScreen
from textual.widgets import (
    Button,
    Checkbox,
    Collapsible,
    Input,
    Label,
    Static,
    Switch,
)

from app.core.exceptions import SortifyBaseError
from app.ui.heading import Heading
from app.ui.layout import ModalBox, ResponsiveModalScreen
from app.ui.notifications import TROUBLESHOOTING_URL
from app.ui.widgets.labeled_switch import LabeledSwitch

logger = logging.getLogger(__name__)

_UI_QUERY_ERRORS: tuple[type[Exception], ...] = (
    NoMatches,
    QueryError,
    ScreenStackError,
    NoScreen,
    LookupError,
    RuntimeError,
)

PRIVACY_GUARANTEE_ANNOUNCEMENT = (
    "[100% On-Device & Offline] Privacy guarantees: 100% local model execution, "
    "zero document cloud telemetry, and encrypted local SQLCipher storage."
)


class WizardModal(ResponsiveModalScreen[None]):
    """Modal dialog for model onboarding wizard."""

    HELP_URL = f"{TROUBLESHOOTING_URL}#granting-consent-and-retrying-the-download"

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-frame {
        padding: 1 2;
        background: $panel;
        border: thick $primary;
        width: 90%;
        max-width: 80;
        min-width: 30;
        height: auto;
        max-height: 90%;
        overflow-y: hidden;
    }
    .modal-box {
        padding: 0;
        border: none;
        width: 100%;
        max-width: 100%;
        min-width: 0;
        max-height: 100%;
        overflow-y: auto;
    }
    .privacy-card {
        border: round $primary;
        padding: 0 1;
        margin-top: 1;
        margin-bottom: 1;
        background: $surface;
        height: auto;
    }
    .privacy-card:focus {
        border: heavy $accent;
    }
    .privacy-badge {
        color: $success;
        text-style: bold;
    }
    .privacy-title {
        color: $accent;
        text-style: bold;
    }
    .privacy-guarantee {
        color: $text;
    }
    .field-label {
        margin-top: 1;
        color: $text;
        text-style: bold;
    }
    .error-banner {
        color: $error;
        text-style: bold;
    }
    .preset-label {
        margin-top: 1;
        color: $text-muted;
    }
    .preset-row {
        width: 100%;
        layout: grid;
        grid-size: 3;
        grid-gutter: 0 1;
        margin-top: 1;
        margin-bottom: 1;
        height: auto;
        min-height: 3;
    }
    .preset-row Button {
        width: 100%;
        min-width: 0;
    }
    .switch-row {
        margin-top: 1;
        margin-bottom: 1;
        height: 3;
        align: left middle;
    }
    .proxy-input-row {
        width: 100%;
        height: auto;
        align: left middle;
    }
    .proxy-input-row Input {
        width: 1fr;
    }
    .proxy-input-row Button {
        width: auto;
        min-width: 8;
        margin-left: 1;
    }
    .button-row {
        height: auto;
        min-height: 4;
        align: right middle;
    }
    .wizard-actions {
        width: 100%;
        height: auto;
        align: right middle;
    }
    .wizard-actions Button {
        margin-left: 1;
    }
    .rule-summary {
        width: 100%;
        height: auto;
        color: $text-muted;
    }
    Button:focus, Checkbox:focus, Switch:focus, Input:focus, .privacy-card:focus {
        border: heavy $accent;
        text-style: bold;
    }
    Collapsible {
        margin-top: 1;
        padding: 0 0 0 1;
        border-top: hkey $primary;
        background: $surface;
        height: auto;
    }
    CollapsibleTitle:focus {
        text-style: bold reverse;
    }
    Checkbox {
        height: 1;
        border: none;
        padding: 0 1;
    }
    WizardModal {
        &.compact .modal-frame {
            padding: 0 1;
            width: 96%;
            max-height: 96%;
        }
        &.narrow .modal-frame {
            padding: 0 1;
            width: 96%;
        }
        &.compact .modal-box, &.narrow .modal-box {
            padding: 0;
            width: 100%;
            max-height: 100%;
        }
        &.narrow .privacy-card {
            padding: 0 1;
            border: round $primary;
        }
        &.compact .privacy-card {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact Collapsible {
            margin-top: 0;
        }
        &.compact .field-label, &.compact .preset-label {
            margin-top: 0;
        }
        &.compact .switch-row {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact .button-row {
            margin-top: 0;
            min-height: 2;
        }
        &.compact .preset-row {
            margin-top: 0;
            margin-bottom: 0;
            min-height: 1;
        }
        &.compact .preset-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
        &.narrow .preset-row {
            grid-size: 2;
        }
        &.narrow .button-row Button,
        &.narrow .wizard-actions Button {
            min-width: 0;
            padding: 0 1;
        }
        &.narrow .proxy-input-row Button {
            min-width: 6;
            padding: 0 1;
        }
    }
    """

    def __init__(self, settings, current_dir: str | None = None):
        super().__init__()
        self.settings = settings
        self.current_dir = current_dir
        self._playground_committed_dir: str | None = None
        self._sample_auto_enabled_by_demo: bool = False
        self._packs_auto_suggested_by_preset: set[str] = set()
        self._updating_preset_packs: bool = False
        self._stage_disabled_manually_unchecked: bool = False
        self._imported_rules_count: int = 0
        self._last_model_status_token: tuple[Any, ...] | None = None
        self._last_model_status_text: str | None = None
        self._model_status_generation: int = 0

    def compose(self) -> ComposeResult:
        """Compose modal dialog children."""
        with ModalBox(classes="modal-frame"):
            with Vertical(classes="modal-body modal-box"):
                yield Heading(
                    "Model Onboarding Wizard [Ctrl+W]",
                    level=1,
                    classes="modal-title",
                    id="modal-title",
                )
                yield Label("Welcome to Sortify TUI.")
                yield Label("Enable AI semantic categorization consent below:")

                priv_card = Vertical(id="privacy-card", classes="privacy-card")
                priv_card.can_focus = True
                priv_card.tooltip = (
                    "Local-first privacy guarantees: 100% local model execution, "
                    "zero document cloud telemetry, and encrypted local SQLCipher storage"
                )
                with priv_card:
                    yield Label(
                        "[100% On-Device & Offline]",
                        classes="privacy-badge",
                        id="privacy-badge",
                    )
                    yield Label(
                        "Local-First Privacy Guarantees:",
                        classes="privacy-title",
                        id="privacy-card-title",
                    )
                    yield Label(
                        "• 100% local model execution: ML classification and clustering run entirely on-device.",
                        classes="privacy-guarantee",
                        id="privacy-guarantee-local",
                    )
                    yield Label(
                        "• Zero document cloud telemetry: Document contents and names are never sent to external servers.",
                        classes="privacy-guarantee",
                        id="privacy-guarantee-telemetry",
                    )
                    yield Label(
                        "• Encrypted local SQLCipher storage: Databases, extracted text, and vectors are encrypted at rest.",
                        classes="privacy-guarantee",
                        id="privacy-guarantee-storage",
                    )

                consent_val = getattr(self.settings, "AI_CONSENT_GRANTED", None)
                if consent_val is None:
                    consent_val = False
                sw_consent = LabeledSwitch(
                    label="AI Consent Granted",
                    value=bool(consent_val),
                    switch_id="switch-consent",
                    tooltip=(
                        "Toggle AI consent for semantic document classification "
                        "([100% On-Device & Offline]: 100% local model execution, "
                        "zero document cloud telemetry, and encrypted local SQLCipher storage)"
                    ),
                )
                self._watch_toggle_control(sw_consent, self.on_switch_changed)
                yield sw_consent

                from app.ui.ai_runtime import get_model_inspection_coordinator

                cached_bundle = (
                    get_model_inspection_coordinator().get_cached_local_model_bundle()
                )
                initial_model_status = (
                    self._format_model_status_text(
                        consent_enabled=bool(consent_val),
                        defer_download=False,
                        bundle=cached_bundle,
                    )
                    if cached_bundle is not None
                    else "Model Status: Checking local AI model weights..."
                )
                self._last_model_status_text = initial_model_status
                yield Label(
                    initial_model_status,
                    id="lbl-wizard-model-status",
                    markup=False,
                )

                yield Heading("Workspace Directory:", level=2, classes="field-label")
                initial_dir = (
                    self.current_dir
                    if getattr(self, "current_dir", None) is not None
                    else (getattr(getattr(self, "app", None), "base_dir", "") or "")
                )
                inp = Input(
                    value=initial_dir,
                    placeholder="Enter absolute workspace directory path...",
                    id="input-dir",
                )
                inp.tooltip = "Enter target directory path to scan and organize"
                yield inp
                yield Static("", id="lbl-error", classes="error-banner")

                yield Label("Quick Presets:", classes="preset-label")
                with Horizontal(classes="preset-row"):
                    p_demo = Button(
                        "Demo Workspace", id="preset-demo", variant="default"
                    )
                    p_demo.tooltip = "Select sandbox demo workspace quick preset"
                    yield p_demo
                    p_dl = Button("Downloads", id="preset-downloads", variant="default")
                    p_dl.tooltip = "Select user Downloads folder quick preset"
                    yield p_dl
                    p_docs = Button(
                        "Documents", id="preset-documents", variant="default"
                    )
                    p_docs.tooltip = "Select user Documents folder quick preset"
                    yield p_docs

                btn_pg = Button(
                    "Try Interactive Sample Playground",
                    id="btn-open-playground",
                    variant="primary",
                )
                btn_pg.tooltip = (
                    "Preview sample documents and live rule classification matrix"
                )
                yield btn_pg

                btn_import = Button(
                    "Import External Rules",
                    id="btn-import-rules",
                    variant="default",
                )
                btn_import.tooltip = "Import existing rules from Hazel, DropIt, Organize YAML, TagSpaces, or Sortify JSON"
                yield btn_import

                from app.core.rule_templates import get_starter_templates

                starter_templates = get_starter_templates()
                starter_collapsible = Collapsible(
                    title=f"Customize Starter Rule Packs ({len(starter_templates)} packs)",
                    collapsed=True,
                    id="wizard-starter-packs-collapsible",
                )
                starter_collapsible.tooltip = (
                    "Expand to customize starter rule template packs and staging mode"
                )
                with starter_collapsible:
                    yield Label(
                        "Select pre-built template packs to populate keyword rules & compliance policies:"
                    )
                    chk_stage_wizard = Checkbox(
                        "Stage new starter rules disabled for review",
                        value=False,
                        id="chk-wizard-stage-disabled",
                    )
                    chk_stage_wizard.tooltip = "Stage newly applied starter template rules in disabled state until reviewed in Active Rule Manager"
                    self._watch_toggle_control(
                        chk_stage_wizard, self.on_checkbox_changed
                    )
                    yield chk_stage_wizard

                    for pack in starter_templates:
                        chk = Checkbox(
                            f"{pack.icon} {pack.title}",
                            value=False,
                            id=f"chk-template-{pack.id}",
                        )
                        chk.tooltip = pack.description
                        self._watch_toggle_control(chk, self.on_checkbox_changed)
                        yield chk

                proxy_val = (
                    str(getattr(self.settings, "PROXY", "") or "")
                    if self.settings is not None
                    else ""
                )
                proxy_decryption_failed = proxy_val.strip() == "<DECRYPTION_FAILED>"
                advanced_collapsible = Collapsible(
                    title="Advanced Setup (Network, Sample Data & Quarantine)",
                    collapsed=not proxy_decryption_failed,
                    id="wizard-advanced-options-collapsible",
                )
                advanced_collapsible.tooltip = "Expand to configure deferred downloads, proxy URL, sample corpus, and compliance quarantine"
                with advanced_collapsible:
                    chk_defer = Checkbox(
                        "Defer model download (metered or offline network)",
                        value=False,
                        id="chk-defer-download",
                    )
                    chk_defer.tooltip = "Skip automatic background model download and sort immediately with local keyword/TF-IDF rules"
                    self._watch_toggle_control(chk_defer, self.on_checkbox_changed)
                    yield chk_defer

                    yield Label("Network Proxy (optional):", classes="preset-label")
                    with Horizontal(classes="proxy-input-row"):
                        inp_proxy = Input(
                            value=proxy_val,
                            placeholder="Optional HTTP/HTTPS proxy URL (e.g. http://proxy.example.com:8080)",
                            password=True,
                            id="input-wizard-proxy",
                        )
                        inp_proxy.tooltip = "Optional HTTP/HTTPS proxy URL used when downloading local AI model weights"
                        yield inp_proxy
                        btn_toggle_proxy = Button(
                            "Show",
                            id="btn-wizard-toggle-proxy",
                            variant="default",
                        )
                        btn_toggle_proxy.tooltip = "Show or hide the network proxy URL"
                        yield btn_toggle_proxy
                    proxy_err_text = (
                        "Proxy setting failed decryption; re-enter or clear the proxy URL."
                        if proxy_decryption_failed
                        else ""
                    )
                    yield Label(
                        proxy_err_text,
                        id="lbl-wizard-proxy-error",
                        classes="error-banner",
                        markup=False,
                    )

                    chk_sample = Checkbox(
                        "Generate Sample Documents",
                        value=False,
                        id="chk-sample-corpus",
                    )
                    chk_sample.tooltip = (
                        "Generate sample document corpus in active workspace directory"
                    )
                    self._watch_toggle_control(chk_sample, self.on_checkbox_changed)
                    yield chk_sample

                    yield Heading(
                        "Compliance Sensitivity Quarantine (Opt-In):",
                        level=2,
                        classes="field-label",
                    )
                    yield Label(
                        "Enable automatic quarantine holds only if you want HIGH or CRITICAL sensitivity files staged for review:"
                    )
                    current_auto_ratings = {
                        str(r).upper()
                        for r in (
                            getattr(self.settings, "AUTO_QUARANTINE_RATINGS", []) or []
                        )
                        if r
                    }
                    sw_quarantine_critical = LabeledSwitch(
                        label="Auto-Quarantine CRITICAL Sensitivity",
                        value="CRITICAL" in current_auto_ratings,
                        switch_id="switch-wizard-quarantine-critical",
                        tooltip="Automatically hold CRITICAL sensitivity documents (e.g. clinical/medical records) in compliance quarantine",
                    )
                    self._watch_toggle_control(
                        sw_quarantine_critical, self.on_switch_changed
                    )
                    yield sw_quarantine_critical
                    sw_quarantine_high = LabeledSwitch(
                        label="Auto-Quarantine HIGH Sensitivity",
                        value="HIGH" in current_auto_ratings,
                        switch_id="switch-wizard-quarantine-high",
                        tooltip="Automatically hold HIGH sensitivity documents (e.g. financial, tax, legal, resume records) in compliance quarantine",
                    )
                    self._watch_toggle_control(
                        sw_quarantine_high, self.on_switch_changed
                    )
                    yield sw_quarantine_high

            with Vertical(classes="button-row"):
                yield Label(
                    self._format_selected_rules_summary(
                        selected_pack_ids=[], stage_disabled=False
                    ),
                    id="lbl-wizard-rule-summary",
                    classes="rule-summary",
                    markup=False,
                )
                with Horizontal(classes="wizard-actions"):
                    btn_help = Button("? Help", id="btn-help", variant="default")
                    btn_help.tooltip = "Open offline troubleshooting guide for AI consent and model downloads"
                    yield btn_help
                    btn_finish = Button(
                        "Finish & Save", id="btn-finish", variant="primary"
                    )
                    btn_finish.tooltip = (
                        "Save AI consent setting and complete onboarding wizard"
                    )
                    yield btn_finish

    def _format_model_status_text(
        self,
        consent_enabled: bool | None = None,
        defer_download: bool | None = None,
        bundle: dict[str, Any] | None = None,
    ) -> str:
        """Build truthful live model status description for the wizard."""
        from app.core.downloader import inspect_local_model_bundle

        if consent_enabled is None:
            try:
                consent_enabled = bool(self.query_one("#switch-consent", Switch).value)
            except _UI_QUERY_ERRORS:
                consent_enabled = bool(
                    getattr(self.settings, "AI_CONSENT_GRANTED", False)
                )

        if defer_download is None:
            try:
                defer_download = bool(
                    self.query_one("#chk-defer-download", Checkbox).value
                )
            except _UI_QUERY_ERRORS:
                defer_download = False

        if bundle is None:
            bundle = inspect_local_model_bundle()
        onnx_available = bool(bundle.get("onnxruntime_available", False))
        if bundle["is_downloading"]:
            pct = int(round(bundle["progress_percent"]))
            return (
                f"Model Status: Downloading local AI model weights ({pct}%) — "
                "workspace sorts with keyword clustering until verification completes."
            )
        if bundle["verified"]:
            if not consent_enabled:
                return (
                    "Model Status: [AI: Disabled] Local AI is disabled — finishing will "
                    "scrub stored document vectors and purge local model weights."
                )
            if not onnx_available:
                return (
                    "Model Status: [AI: Fallback] Verified weights on disk, but optional "
                    "'onnxruntime' is absent — install 'smart-autosorter[ml]' for semantic vectors "
                    "(using local keyword/TF-IDF fallback)."
                )
            return "Model Status: [AI: Active] Verified local AI model weights ready on disk."
        if bundle["disk_bundle_status"] in ("incomplete", "corrupted"):
            reason = bundle["detail"]
            if consent_enabled and not defer_download:
                if not onnx_available:
                    from app.core.model_registry import get_ml_extra_install_hint

                    return (
                        f"Model Status: [AI: Fallback] Unverified/incomplete weights ({reason}) — "
                        "skipping 80 MB download because 'onnxruntime' is absent; "
                        f"run {get_ml_extra_install_hint()} to enable semantic vectors "
                        "(local keyword/TF-IDF sorting is active)."
                    )
                return (
                    f"Model Status: Unverified/incomplete weights ({reason}) — "
                    "fresh background download will start on Finish."
                )
            return (
                f"Model Status: [AI: Fallback] Unverified/incomplete weights ({reason}) — "
                "using local keyword/TF-IDF fallback."
            )
        if consent_enabled and not defer_download:
            if not onnx_available:
                from app.core.model_registry import get_ml_extra_install_hint

                return (
                    "Model Status: [AI: Fallback] Missing local model weights — "
                    "skipping 80 MB download because 'onnxruntime' is not installed. "
                    f"Local keyword/TF-IDF sorting is active; run {get_ml_extra_install_hint()} "
                    "to enable semantic vectors."
                )
            return (
                "Model Status: Missing local model weights — background download (~80 MB) "
                "will start automatically on Finish."
            )
        if consent_enabled and defer_download:
            return (
                "Model Status: [AI: Fallback] Missing local model weights — download deferred "
                "(using local keyword/TF-IDF fallback)."
            )
        return (
            "Model Status: Missing local model weights — AI disabled "
            "(using local keyword/TF-IDF sorting)."
        )

    def _selected_pack_rule_totals(
        self, selected_pack_ids: list[str] | None = None
    ) -> tuple[int, int, int]:
        """Return (pack_count, keyword_rule_count, policy_count) for selected starter packs."""
        from app.core.rule_templates import get_starter_templates

        ids = (
            set(selected_pack_ids)
            if selected_pack_ids is not None
            else set(self._get_selected_pack_ids())
        )
        kw_keys: set[str] = set()
        pol_count = 0
        matched_packs = 0
        for pack in get_starter_templates():
            if pack.id in ids:
                matched_packs += 1
                kw_keys.update(k.lower() for k in pack.keyword_rules)
                pol_count += len(pack.policies)
        return matched_packs, len(kw_keys), pol_count

    def _is_stage_disabled(self) -> bool:
        """Return True when selected starter rules should be staged disabled for review."""
        try:
            return bool(self.query_one("#chk-wizard-stage-disabled", Checkbox).value)
        except NoMatches:
            return False

    def _format_selected_rules_summary(
        self,
        selected_pack_ids: list[str] | None = None,
        stage_disabled: bool | None = None,
    ) -> str:
        """Build concise summary of selected starter rules and target folders pinned above Finish."""
        from app.core.rule_templates import get_starter_templates

        ids = (
            list(selected_pack_ids)
            if selected_pack_ids is not None
            else self._get_selected_pack_ids()
        )
        pack_count, kw_count, pol_count = self._selected_pack_rule_totals(ids)
        pack_word = "pack" if pack_count == 1 else "packs"
        rule_word = "rule" if kw_count == 1 else "rules"
        pol_word = "policy" if pol_count == 1 else "policies"
        base = (
            f"Selected: {kw_count} keyword {rule_word}, "
            f"{pol_count} {pol_word} ({pack_count} {pack_word})"
        )
        imported_suffix = ""
        if self._imported_rules_count > 0:
            imp_word = "rule" if self._imported_rules_count == 1 else "rules"
            imported_suffix = f" (+{self._imported_rules_count} imported {imp_word})"
        if not ids:
            return f"{base}{imported_suffix}"

        is_staged = (
            self._is_stage_disabled()
            if stage_disabled is None
            else bool(stage_disabled)
        )
        mode_label = "staged disabled" if is_staged else "active"
        base_with_mode = f"{base}{imported_suffix} [{mode_label}]"

        targets: list[str] = []
        id_set = set(ids)
        for pack in get_starter_templates():
            if pack.id not in id_set:
                continue
            for folder in pack.keyword_rules.values():
                if folder not in targets:
                    targets.append(folder)
            for pol in pack.policies:
                t_path = str(pol.get("target_path", "")).strip()
                if t_path and t_path not in targets:
                    targets.append(t_path)
            for cat_folder in pack.extension_categories:
                if cat_folder not in targets:
                    targets.append(str(cat_folder))
        if not targets:
            return base_with_mode
        shown = ", ".join(targets[:3])
        if len(targets) > 3:
            shown = f"{shown} +{len(targets) - 3}"
        return f"{base_with_mode} -> {shown}"

    def _refresh_rule_summary_label(self) -> None:
        """Refresh the pinned starter rule counter label inside the button row."""
        try:
            lbl = self.query_one("#lbl-wizard-rule-summary", Label)
        except NoMatches:
            return
        lbl.update(self._format_selected_rules_summary())

    def _compute_model_status_token(self) -> tuple[Any, ...]:
        """Build an in-memory change token combining AI poll state, consent, and defer toggles."""
        from app.ui.ai_runtime import compute_ai_poll_token

        try:
            consent_enabled = bool(self.query_one("#switch-consent", Switch).value)
        except (NoMatches, LookupError, AttributeError):
            consent_enabled = bool(getattr(self.settings, "AI_CONSENT_GRANTED", False))

        try:
            defer_download = bool(self.query_one("#chk-defer-download", Checkbox).value)
        except (NoMatches, LookupError, AttributeError):
            defer_download = False

        return (compute_ai_poll_token(self), consent_enabled, defer_download)

    async def _refresh_model_status_async(
        self,
        generation: int,
        consent_enabled: bool,
        defer_download: bool,
    ) -> None:
        """Inspect local model bundle off-thread and update wizard status label if still current."""
        from app.ui.ai_runtime import get_model_inspection_coordinator

        coordinator = get_model_inspection_coordinator()
        try:
            bundle = await coordinator.inspect_local_model_bundle()
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError):
            return
        if not self.is_mounted or generation != self._model_status_generation:
            return
        text = self._format_model_status_text(
            consent_enabled=consent_enabled,
            defer_download=defer_download,
            bundle=bundle,
        )
        if text == self._last_model_status_text:
            return
        try:
            lbl = self.query_one("#lbl-wizard-model-status", Label)
            lbl.update(text)
            self._last_model_status_text = text
        except (NoMatches, LookupError, AttributeError):
            pass

    def _refresh_model_status_label(self) -> None:
        """Refresh the live model status label inside the wizard when state changes."""
        from functools import partial

        from app.ui.ai_runtime import get_model_inspection_coordinator

        if not self.is_attached:
            return
        token = self._compute_model_status_token()
        if token == self._last_model_status_token:
            return
        self._last_model_status_token = token
        _, consent_enabled, defer_download = token
        coordinator = get_model_inspection_coordinator()
        generation = coordinator.next_generation()
        self._model_status_generation = generation
        try:
            self.run_worker(
                partial(
                    self._refresh_model_status_async,
                    generation,
                    bool(consent_enabled),
                    bool(defer_download),
                ),
                name="wizard_model_status",
                group="wizard_model_status",
                exclusive=False,
            )
        except (RuntimeError, LookupError, AttributeError):
            return

    def _show_error(self, message: str, focus_selector: str = "#input-dir") -> None:
        """Display inline error banner, announce message, and focus target input."""
        banner = self.query("#lbl-error")
        if banner:
            banner.first(Static).update(message)
        self.announce(message, priority="assertive")
        target = self.query(focus_selector)
        if target:
            target.first().focus()

    @on(Button.Pressed, "#btn-wizard-toggle-proxy")
    def action_toggle_proxy_visibility(self) -> None:
        """Toggle masking of the optional network proxy input."""
        try:
            inp_proxy = self.query_one("#input-wizard-proxy", Input)
            btn_toggle = self.query_one("#btn-wizard-toggle-proxy", Button)
        except NoMatches:
            return
        inp_proxy.password = not inp_proxy.password
        if inp_proxy.password:
            btn_toggle.label = "Show"
            self.announce("Network proxy input hidden.")
        else:
            btn_toggle.label = "Hide"
            self.announce("Network proxy input revealed.")

    @on(Input.Changed, "#input-wizard-proxy")
    def on_proxy_input_changed(self, event: Input.Changed) -> None:
        """Clear proxy error and general error banner when user edits proxy URL."""
        with contextlib.suppress(NoMatches):
            lbl = self.query_one("#lbl-wizard-proxy-error", Label)
            if event.value.strip() == "<DECRYPTION_FAILED>":
                lbl.update(
                    "Proxy setting failed decryption; re-enter or clear the proxy URL."
                )
            else:
                lbl.update("")
        banner = self.query("#lbl-error")
        if banner:
            banner.first(Static).update("")

    @on(Input.Changed, "#input-dir")
    def on_input_changed(self, event: Input.Changed) -> None:
        """Clear error banner when user changes directory path."""
        banner = self.query("#lbl-error")
        if banner:
            banner.first(Static).update("")

    @on(Input.Submitted, "#input-dir")
    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Finish wizard when Enter is pressed inside directory input."""
        self.action_finish()

    def _clear_auto_suggested_packs(self) -> None:
        """Clear starter packs that were auto-suggested by a quick preset without touching manual selections."""
        import contextlib

        if not self._packs_auto_suggested_by_preset:
            return
        self._updating_preset_packs = True
        try:
            for pack_id in list(self._packs_auto_suggested_by_preset):
                with contextlib.suppress(NoMatches):
                    self.query_one(f"#chk-template-{pack_id}", Checkbox).value = False
            self._packs_auto_suggested_by_preset.clear()
        finally:
            self._updating_preset_packs = False
        self._refresh_rule_summary_label()

    @on(Button.Pressed, "#preset-demo")
    def action_preset_demo(self) -> None:
        """Select app-dir demo workspace quick preset, enable sample generation, and activate demo starter packs."""
        from app.demo import get_demo_workspace_dir

        path = str(get_demo_workspace_dir())
        if not os.path.exists(path):
            try:
                os.makedirs(path, exist_ok=True)
            except OSError as exc:
                self._show_error(f"Failed to create directory '{path}': {exc}")
                return
        self._set_directory_input(path, "demo workspace")
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            chk_sample = self.query_one("#chk-sample-corpus", Checkbox)
            if not chk_sample.value:
                self._sample_auto_enabled_by_demo = True
                chk_sample.value = True
        self._apply_preset_starter_packs(
            "demo", "Demo Workspace", default_stage_disabled=False
        )

    def _apply_preset_starter_packs(
        self,
        preset: str,
        preset_label: str,
        *,
        default_stage_disabled: bool = True,
    ) -> None:
        """Clear prior auto-suggested packs and select recommended packs for ``preset``, preserving manual toggles."""
        import contextlib

        from app.core.rule_templates import get_recommended_starter_pack_ids

        self._clear_auto_suggested_packs()
        suggested = get_recommended_starter_pack_ids(preset)
        self._updating_preset_packs = True
        try:
            for pack_id in suggested:
                with contextlib.suppress(NoMatches):
                    chk = self.query_one(f"#chk-template-{pack_id}", Checkbox)
                    if not chk.value:
                        chk.value = True
                        self._packs_auto_suggested_by_preset.add(pack_id)
            if suggested:
                with contextlib.suppress(NoMatches):
                    chk_stage = self.query_one("#chk-wizard-stage-disabled", Checkbox)
                    if default_stage_disabled:
                        if (
                            not self._stage_disabled_manually_unchecked
                            and not chk_stage.value
                        ):
                            with chk_stage.prevent(Checkbox.Changed):
                                chk_stage.value = True
                    elif chk_stage.value:
                        with chk_stage.prevent(Checkbox.Changed):
                            chk_stage.value = False
        finally:
            self._updating_preset_packs = False
        if suggested:
            with contextlib.suppress(NoMatches):
                self.query_one(
                    "#wizard-starter-packs-collapsible", Collapsible
                ).collapsed = False
        self._refresh_rule_summary_label()
        if suggested:
            mode_text = (
                "staged disabled for review" if self._is_stage_disabled() else "active"
            )
            self.announce(
                f"Selected {len(suggested)} {preset_label} starter packs ({mode_text})."
            )

    @on(Button.Pressed, "#preset-downloads")
    def action_preset_downloads(self) -> None:
        """Select user Downloads folder quick preset and apply Downloads starter packs."""
        path = os.path.expanduser("~/Downloads")
        if self._sample_auto_enabled_by_demo:
            self._sample_auto_enabled_by_demo = False
            with contextlib.suppress(*_UI_QUERY_ERRORS):
                self.query_one("#chk-sample-corpus", Checkbox).value = False
        self._set_directory_input(path, "Downloads")
        self._apply_preset_starter_packs("downloads", "Downloads")

    @on(Button.Pressed, "#preset-documents")
    def action_preset_documents(self) -> None:
        """Select user Documents folder quick preset and apply Documents starter packs."""
        path = os.path.expanduser("~/Documents")
        if self._sample_auto_enabled_by_demo:
            self._sample_auto_enabled_by_demo = False
            with contextlib.suppress(*_UI_QUERY_ERRORS):
                self.query_one("#chk-sample-corpus", Checkbox).value = False
        self._set_directory_input(path, "Documents")
        self._apply_preset_starter_packs("documents", "Documents")

    def _set_directory_input(self, path: str, preset_name: str) -> None:
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            inp = self.query_one("#input-dir", Input)
            inp.value = path
        self.announce(f"Selected {preset_name} preset: {path}")
        from app.ui.modals.edit import DirectorySelectModal

        err = DirectorySelectModal._validate_directory_path(
            path, settings=self.settings
        )
        if err:
            self._show_error(err)
        else:
            with contextlib.suppress(*_UI_QUERY_ERRORS):
                self.query_one("#lbl-error", Static).update("")

    def on_mount(self) -> None:
        """Focus switch on mount, refresh model status, and emit screen reader announcement."""
        super().on_mount()
        self._refresh_model_status_label()
        self._refresh_rule_summary_label()
        self.set_interval(0.5, self._refresh_model_status_label)
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            self.query_one("#switch-consent", Switch).focus()
        self.announce("Opened model onboarding wizard dialog.")

    @on(events.DescendantFocus)
    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        """Announce privacy disclosure when focus lands on AI consent switch or privacy card."""
        widget_id = getattr(event.widget, "id", None)
        if widget_id == "switch-consent":
            self.announce(
                f"AI Consent switch focused. {PRIVACY_GUARANTEE_ANNOUNCEMENT}"
            )
        elif widget_id == "privacy-card":
            self.announce(
                f"Privacy disclosure card focused. {PRIVACY_GUARANTEE_ANNOUNCEMENT}"
            )
        elif widget_id == "input-dir":
            self.announce(
                "Workspace directory input focused. Enter path or choose a quick preset."
            )

    @on(Switch.Changed)
    def on_switch_changed(self, event: Switch.Changed) -> None:
        """Announce switch state changes for screen reader accessibility."""
        if self._should_skip_bubbled_toggle_event(event):
            return
        switch_id = (
            getattr(event.switch, "id", None)
            or getattr(event.control, "id", None)
            or ""
        )
        value = bool(event.value)
        if switch_id == "switch-consent":
            state = "enabled" if value else "disabled"
            self._refresh_model_status_label()
            self.announce(f"AI consent {state}. {PRIVACY_GUARANTEE_ANNOUNCEMENT}")
        elif switch_id == "switch-sample-corpus":
            state = "enabled" if value else "disabled"
            self.announce(f"Sample document corpus generation {state}.")
        elif switch_id == "switch-wizard-quarantine-critical":
            state = "enabled" if value else "disabled"
            self.announce(f"Automatic CRITICAL sensitivity quarantine {state}.")
        elif switch_id == "switch-wizard-quarantine-high":
            state = "enabled" if value else "disabled"
            self.announce(f"Automatic HIGH sensitivity quarantine {state}.")

    @on(Collapsible.Toggled)
    def on_collapsible_toggled(self, event: Collapsible.Toggled) -> None:
        """Announce section expand/collapse state for screen reader accessibility."""
        state = "collapsed" if event.collapsible.collapsed else "expanded"
        self.announce(f"{event.collapsible.title} section {state}.")

    @on(Checkbox.Changed)
    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        """Announce starter template and provisioning checkbox selection state changes."""
        if self._should_skip_bubbled_toggle_event(event):
            return
        chk_id = (
            getattr(event.checkbox, "id", None)
            or getattr(event.control, "id", None)
            or ""
        )
        value = bool(event.value)
        if chk_id == "chk-defer-download":
            self._refresh_model_status_label()
            state = "deferred" if value else "automatic"
            self.announce(f"Model download mode set to {state}.")
            return

        if chk_id == "chk-sample-corpus":
            state = "enabled" if value else "disabled"
            self.announce(f"Sample document corpus generation {state}.")
            return

        if chk_id == "chk-wizard-stage-disabled":
            if not self._updating_preset_packs:
                self._stage_disabled_manually_unchecked = not value
            self._refresh_rule_summary_label()
            mode = "disabled for review" if value else "enabled immediately"
            self.announce(f"Starter rule staging mode set to {mode}.")
            return

        prefix = ""
        if chk_id.startswith("chk-template-"):
            prefix = "chk-template-"
        elif chk_id.startswith("chk-gallery-"):
            prefix = "chk-gallery-"
        else:
            return

        pack_id = chk_id[len(prefix) :]
        if not self._updating_preset_packs and not value:
            self._packs_auto_suggested_by_preset.discard(pack_id)
        self._refresh_rule_summary_label()
        from app.core.rule_templates import get_starter_templates

        for pack in get_starter_templates():
            if pack.id == pack_id:
                state = "selected" if value else "deselected"
                self.announce(f"{pack.title} template pack {state}.")
                break

    def _get_selected_pack_ids(self) -> list[str]:
        """Return starter template pack IDs currently checked in the wizard."""
        from app.core.rule_templates import get_starter_templates

        selected: list[str] = []
        for pack in get_starter_templates():
            with contextlib.suppress(*_UI_QUERY_ERRORS):
                if self.query_one(f"#chk-template-{pack.id}", Checkbox).value:
                    selected.append(pack.id)
        return selected

    def _sync_from_playground(self, payload: dict) -> None:
        """Synchronize starter pack toggles and committed sandbox directory from SamplePlaygroundModal."""
        from app.core.rule_templates import get_starter_templates

        selected_packs = set(payload.get("selected_packs") or [])
        self._packs_auto_suggested_by_preset.clear()
        for pack in get_starter_templates():
            with contextlib.suppress(*_UI_QUERY_ERRORS):
                chk = self.query_one(f"#chk-template-{pack.id}", Checkbox)
                desired = pack.id in selected_packs
                if chk.value != desired:
                    chk.value = desired
        if "stage_disabled" in payload:
            with contextlib.suppress(NoMatches):
                self.query_one("#chk-wizard-stage-disabled", Checkbox).value = bool(
                    payload["stage_disabled"]
                )
        self._refresh_rule_summary_label()

        if payload.get("committed"):
            committed_dir = str(payload.get("target_dir") or "").strip()
            if committed_dir:
                self.current_dir = committed_dir
                self._playground_committed_dir = committed_dir
                with contextlib.suppress(*_UI_QUERY_ERRORS):
                    self.query_one("#input-dir", Input).value = committed_dir
                with contextlib.suppress(*_UI_QUERY_ERRORS):
                    self.query_one("#chk-sample-corpus", Checkbox).value = False
                    self._sample_auto_enabled_by_demo = False

    @on(Button.Pressed, "#btn-open-playground")
    def action_open_playground(self) -> None:
        """Open interactive sample playground modal screen with bidirectional state sync."""
        from app.ui.modals.sample_playground import SamplePlaygroundModal

        target_dir = ""
        with contextlib.suppress(*_UI_QUERY_ERRORS, OSError, ValueError):
            val = self.query_one("#input-dir", Input).value.strip()
            if val:
                target_dir = os.path.abspath(os.path.expanduser(val))
        if not target_dir:
            target_dir = getattr(self.app, "base_dir", "") or os.getcwd()

        self.app.push_screen(
            SamplePlaygroundModal(
                self.settings,
                target_dir=target_dir,
                initial_selected_packs=self._get_selected_pack_ids() or None,
                on_sync=self._sync_from_playground,
                initial_stage_disabled=self._is_stage_disabled(),
            )
        )

    @on(Button.Pressed, "#btn-import-rules")
    def action_import_rules(self) -> None:
        """Open external rule importer modal from the onboarding wizard."""
        from app.ui.modals.rules import RuleImportModal

        self.announce("Opening external rule importer modal.")

        def on_import_closed(result: Any | None = None) -> None:
            if result is not None:
                imported_total = (
                    len(getattr(result, "keyword_rules", {}) or {})
                    + len(getattr(result, "disabled_keyword_rules", {}) or {})
                    + len(getattr(result, "learned_rules", {}) or {})
                    + len(getattr(result, "disabled_learned_rules", {}) or {})
                    + len(getattr(result, "policies", []) or {})
                    + len(getattr(result, "extension_categories", {}) or {})
                    + len(getattr(result, "disabled_extension_categories", {}) or {})
                )
                self._imported_rules_count += imported_total
                self._refresh_rule_summary_label()
                rule_word = "rule" if imported_total == 1 else "rules"
                self.announce(
                    f"Imported {imported_total} external {rule_word} into settings."
                )
            else:
                self.announce("Returned to onboarding wizard.")

        self.app.push_screen(RuleImportModal(self.settings), on_import_closed)

    @on(Button.Pressed, "#btn-finish")
    def action_finish(self) -> None:
        """Finish wizard, validate directory, save consent/proxy, start background provisioning, and scan."""
        raw_dir = ""
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            raw_dir = self.query_one("#input-dir", Input).value.strip()

        from app.ui.modals.edit import DirectorySelectModal

        err = DirectorySelectModal._validate_directory_path(
            raw_dir, settings=self.settings
        )
        if err:
            self._show_error(err)
            return
        chosen_dir = os.path.abspath(os.path.expanduser(raw_dir))

        from app.core.network_guard import validate_proxy_url

        proxy_val = ""
        try:
            proxy_val = self.query_one("#input-wizard-proxy", Input).value.strip()
        except _UI_QUERY_ERRORS:
            proxy_val = str(getattr(self.settings, "PROXY", "") or "").strip()

        try:
            if proxy_val == "<DECRYPTION_FAILED>":
                raise ValueError(
                    "Proxy setting failed decryption; re-enter or clear the proxy URL."
                )
            proxy_val = validate_proxy_url(proxy_val)
        except ValueError as exc:
            err_msg = str(exc)
            with contextlib.suppress(NoMatches):
                self.query_one(
                    "#wizard-advanced-options-collapsible", Collapsible
                ).collapsed = False
            with contextlib.suppress(NoMatches):
                self.query_one("#lbl-wizard-proxy-error", Label).update(err_msg)
            self._show_error(err_msg, focus_selector="#input-wizard-proxy")
            return

        with contextlib.suppress(NoMatches):
            self.query_one("#lbl-wizard-proxy-error", Label).update("")

        try:
            consent = bool(self.query_one("#switch-consent", Switch).value)
        except (NoMatches, LookupError, AttributeError):
            consent = False
        if consent:
            self.settings.AI_CONSENT_GRANTED = True
            self._complete_finish(chosen_dir, proxy_val, consent=True)
            return

        from app.core.consent import disable_ai_consent_settings
        from app.ui.modals.consent_coordinator import (
            prompt_consent_revocation_if_needed,
            revoke_ai_consent,
        )

        app_db = None
        with contextlib.suppress(AttributeError, RuntimeError):
            app_db = getattr(self.app, "db", None)

        prior_consent = getattr(self.settings, "AI_CONSENT_GRANTED", None) is True

        def _on_confirm() -> None:
            revoke_ai_consent(self, self.settings, db=app_db)
            self._complete_finish(chosen_dir, proxy_val, consent=False)

        def _on_cancel() -> None:
            if prior_consent:
                with contextlib.suppress(NoMatches, LookupError, AttributeError):
                    self.query_one("#switch-consent", Switch).value = True
                self._refresh_model_status_label()
            self.announce(
                "AI consent revocation cancelled; existing consent and local AI "
                "artifacts were preserved.",
                priority="polite",
            )

        def _on_no_artifacts() -> None:
            disable_ai_consent_settings(self.settings)
            self._complete_finish(chosen_dir, proxy_val, consent=False)

        scheduled = prompt_consent_revocation_if_needed(
            self,
            prior_consent=prior_consent,
            on_confirm=_on_confirm,
            on_cancel=_on_cancel,
            on_no_artifacts=_on_no_artifacts,
            db=app_db,
        )
        if not scheduled:
            if not prior_consent:
                _on_no_artifacts()
            else:
                _on_cancel()

    def _complete_finish(
        self,
        chosen_dir: str,
        proxy_val: str,
        *,
        consent: bool,
    ) -> None:
        """Persist wizard settings, apply starter packs, start provisioning, and dismiss."""
        self.settings.PROXY = proxy_val

        existing_ratings = [
            str(r).upper()
            for r in (getattr(self.settings, "AUTO_QUARANTINE_RATINGS", []) or [])
            if r and str(r).upper() not in ("CRITICAL", "HIGH")
        ]
        try:
            q_crit = self.query_one("#switch-wizard-quarantine-critical", Switch).value
        except _UI_QUERY_ERRORS:
            q_crit = "CRITICAL" in {
                str(r).upper()
                for r in (getattr(self.settings, "AUTO_QUARANTINE_RATINGS", []) or [])
            }
        try:
            q_high = self.query_one("#switch-wizard-quarantine-high", Switch).value
        except _UI_QUERY_ERRORS:
            q_high = "HIGH" in {
                str(r).upper()
                for r in (getattr(self.settings, "AUTO_QUARANTINE_RATINGS", []) or [])
            }

        updated_ratings: list[str] = []
        if q_crit:
            updated_ratings.append("CRITICAL")
        if q_high:
            updated_ratings.append("HIGH")
        for extra_r in existing_ratings:
            if extra_r not in updated_ratings:
                updated_ratings.append(extra_r)
        with contextlib.suppress(AttributeError, TypeError, ValueError, OSError):
            self.settings.AUTO_QUARANTINE_RATINGS = updated_ratings

        defer_download = False
        try:
            defer_download = bool(self.query_one("#chk-defer-download", Checkbox).value)
        except _UI_QUERY_ERRORS:
            defer_download = False

        gen_sample = False
        try:
            gen_sample = self.query_one("#chk-sample-corpus", Checkbox).value
        except _UI_QUERY_ERRORS:
            with contextlib.suppress(*_UI_QUERY_ERRORS):
                gen_sample = self.query_one("#switch-sample-corpus", Switch).value

        from app.core.sample_corpus import (
            commit_sample_workspace,
            resolve_sample_dataset_dir,
        )

        target_dir = chosen_dir
        if gen_sample:
            sample_fn = getattr(self.app, "_sample_dataset_dir", None)
            if chosen_dir == self._playground_committed_dir:
                sample_target = chosen_dir
            elif callable(sample_fn):
                sample_target = sample_fn(chosen_dir)
            else:
                sample_target = resolve_sample_dataset_dir(chosen_dir)

            target_dir = sample_target

        selected_packs = self._get_selected_pack_ids()
        stage_disabled = self._is_stage_disabled()

        try:
            commit_result = commit_sample_workspace(
                target_dir,
                self.settings,
                selected_packs,
                stage_disabled=stage_disabled,
                generate_files=gen_sample,
                save_settings=True,
                validate_path=False,
            )
        except (OSError, ValueError, RuntimeError, SortifyBaseError) as exc:
            logger.error(f"Failed to finalize onboarding workspace: {exc}")
            err_msg = f"Failed to save onboarding workspace: {exc}"
            self._show_error(err_msg)
            notify_fn = getattr(self.app, "notify", None)
            if callable(notify_fn):
                notify_fn(err_msg, severity="error")
            return

        target_dir = commit_result.target_dir
        if gen_sample:
            if commit_result.reused_existing_files:
                self.announce(f"Using the existing sample dataset in '{target_dir}'.")
            else:
                self.announce(f"Generated sample document corpus in '{target_dir}'.")

        toast_msg = "Saved onboarding settings (0 starter rules added)."
        if selected_packs:
            pack_count = len(commit_result.applied_packs)
            state_word = "staged" if stage_disabled else "active"
            action_word = "Staged" if stage_disabled else "Applied"
            if commit_result.added_keywords > 0 or commit_result.added_policies > 0:
                toast_msg = (
                    f"{action_word} {pack_count} starter pack(s): "
                    f"added {commit_result.added_keywords} keyword rule(s) "
                    f"and {commit_result.added_policies} policy rule(s)."
                )
            else:
                toast_msg = (
                    f"Saved {pack_count} starter pack(s) "
                    f"({commit_result.total_keywords} keyword rule(s) and "
                    f"{commit_result.total_policies} policy rule(s) {state_word})."
                )

        self.announce(toast_msg)
        notify_fn = getattr(self.app, "notify", None)
        if callable(notify_fn):
            notify_fn(toast_msg)

        if consent and not defer_download:
            try:
                from app.core.downloader import (
                    DEFAULT_MODEL_URL,
                    DownloadManager,
                    is_onnxruntime_available,
                    resolve_default_model_dir,
                    verify_downloaded_model,
                )

                if not is_onnxruntime_available():
                    from app.core.model_registry import get_ml_extra_install_hint

                    skip_msg = (
                        "Skipped ONNX model download ([AI: Fallback]): optional 'onnxruntime' "
                        "is not installed. Local keyword/TF-IDF sorting is active; run "
                        f"{get_ml_extra_install_hint()} for semantic vectors."
                    )
                    logger.info(skip_msg)
                    self.announce(skip_msg)
                else:
                    model_dir = resolve_default_model_dir()
                    dm = DownloadManager.get_instance()
                    if proxy_val:
                        dm.update_proxy(proxy_val)
                        dm.get_opener()
                    if not dm.state.get(
                        "is_downloading", False
                    ) and not verify_downloaded_model(model_dir):
                        dm.start_download(
                            DEFAULT_MODEL_URL,
                            model_dir,
                            proxy=proxy_val,
                            settings=self.settings,
                        )
                        self.announce(
                            "Started background AI model download. Using local keyword clustering until verification completes."
                        )
            except (OSError, ValueError, RuntimeError, SortifyBaseError) as dl_exc:
                from app.ui.notifications import notify

                download_help_url = f"{TROUBLESHOOTING_URL}#model-download-failures"
                logger.warning(
                    f"Background model provisioning could not start during onboarding: {dl_exc}"
                )
                msg = (
                    f"Model download unavailable ({dl_exc}). "
                    "Continuing with local keyword clustering."
                )
                notify(msg, type="warning", help_url=download_help_url)
                self.announce(msg, help_url=download_help_url)

        if hasattr(self.app, "base_dir"):
            setattr(self.app, "base_dir", target_dir)
        if hasattr(self.app, "source_dirs"):
            setattr(self.app, "source_dirs", [target_dir])

        update_status_fn = getattr(self.app, "update_status", None)
        if callable(update_status_fn):
            with contextlib.suppress(*_UI_QUERY_ERRORS, AttributeError):
                update_status_fn()

        update_cta = getattr(self.app, "_update_onboarding_cta_visibility", None)
        if callable(update_cta):
            with contextlib.suppress(*_UI_QUERY_ERRORS, AttributeError):
                update_cta()
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            ws_state = self.app.query_one("#onboarding-workspace-state", Static)
            ws_state.update(f"Active Workspace: {target_dir}")

        self.announce(
            "Finished model onboarding wizard, saved consent settings, and applied selected starter rule templates."
        )
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            self.set_focus(None)
        self.dismiss(None)

        scan_fn = getattr(self.app, "action_scan_directory", None)
        if callable(scan_fn):
            scan_fn()

    def action_cancel(self) -> None:
        """Cancel wizard on Escape key press."""
        if hasattr(self.app, "_wizard_dismissed_this_session"):
            setattr(self.app, "_wizard_dismissed_this_session", True)
        self.announce("Closed model onboarding wizard dialog.")
        self.dismiss(None)
