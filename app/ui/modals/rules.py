"""Rule template gallery and rule import dialogs."""

import contextlib
import copy
from pathlib import Path
from typing import Any, ClassVar

from textual import events, on, work
from textual.app import ComposeResult, ScreenStackError
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches, QueryError
from textual.dom import NoScreen
from textual.timer import Timer
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Input,
    Label,
    Select,
    Static,
    TabbedContent,
    TabPane,
)
from textual.worker import Worker, get_current_worker

from app.core.exceptions import SortifyBaseError
from app.ui.heading import Heading
from app.ui.layout import ModalBox, ResponsiveModalScreen
from app.ui.modals.unsaved import UnsavedChangesModal, _UnsavedChangesGuardMixin

_UI_QUERY_ERRORS: tuple[type[Exception], ...] = (
    NoMatches,
    QueryError,
    ScreenStackError,
    NoScreen,
    LookupError,
    RuntimeError,
)


def _is_select_blank(value: object) -> bool:
    """Return True when a Textual Select value is unset or blank."""
    return not value or value == Select.NULL


_GLOBAL_RULE_SCOPE_VALUE = "__global__"


class _CancelToCloseMixin:
    """Mixin delegating Escape `action_cancel` to `action_close`."""

    def action_cancel(self) -> None:
        """Cancel on Escape key."""
        close_fn = getattr(self, "action_close", None)
        if callable(close_fn):
            close_fn()


class TemplateGalleryModal(_CancelToCloseMixin, ResponsiveModalScreen[None]):
    """Split-pane modal screen for inspecting, staging, and applying starter rule template packs."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-box {
        width: 96%;
        max-width: 124;
        max-height: 92%;
    }
    .gallery-header-row {
        width: 100%;
        height: auto;
        margin-bottom: 0;
    }
    .gallery-scope-badge {
        width: 1fr;
        color: $accent;
        text-style: bold;
    }
    .gallery-staging-badge {
        width: auto;
        color: $success;
        text-style: bold;
    }
    #chk-gallery-stage-disabled {
        height: auto;
        border: none;
        padding: 0;
        margin-top: 0;
        margin-bottom: 0;
    }
    #chk-gallery-stage-disabled:focus {
        border: none;
        background: $boost;
        color: $accent;
        text-style: bold;
    }
    .gallery-split-panes {
        width: 100%;
        height: auto;
        margin-top: 1;
    }
    .gallery-packs-pane {
        width: 35%;
        height: auto;
        max-height: 16;
        overflow-y: auto;
        padding-right: 1;
        border-right: solid $primary;
    }
    .gallery-preview-pane {
        width: 65%;
        height: auto;
        padding-left: 1;
    }
    .pane-header {
        color: $accent;
        text-style: bold;
        margin-bottom: 0;
    }
    .template-card {
        margin-top: 0;
        margin-bottom: 0;
        padding: 0;
        height: auto;
    }
    .template-card-top {
        width: 100%;
        height: auto;
    }
    .template-card-top Checkbox {
        width: 1fr;
        height: auto;
        border: none;
        padding: 0;
        margin: 0;
    }
    .template-card-top Checkbox:focus {
        border: none;
        background: $boost;
        color: $accent;
        text-style: bold;
    }
    .pack-badge {
        width: auto;
        margin-left: 1;
        text-style: bold;
    }
    .badge-active {
        color: $success;
    }
    .badge-staged {
        color: $warning;
    }
    .badge-partial {
        color: $accent;
    }
    .badge-none {
        color: $text-muted;
    }
    .template-desc {
        display: none;
    }
    .gallery-summary {
        color: $text-muted;
        margin-top: 1;
    }
    #dt-template-preview {
        width: 100%;
        height: 12;
        min-height: 6;
        border: solid $accent;
    }
    .gallery-conflict-bar {
        color: $text-muted;
        margin-top: 0;
    }
    .gallery-conflict-warning {
        color: $warning;
        text-style: bold;
    }
    .button-row {
        layout: grid;
        grid-size: 2;
        grid-columns: 1fr 1fr;
        grid-gutter: 0 1;
    }
    .button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus, Checkbox:focus, DataTable:focus {
        border: heavy $accent;
        text-style: bold;
    }
    TemplateGalleryModal {
        &.compact .modal-title {
            margin-bottom: 0;
        }
        &.compact .gallery-header-row {
            margin-bottom: 0;
        }
        &.compact .gallery-split-panes {
            margin-top: 0;
        }
        &.compact .gallery-packs-pane {
            max-height: 9;
        }
        &.compact .template-card {
            margin-top: 0;
            margin-bottom: 0;
            border: none;
            padding: 0;
        }
        &.compact .template-desc {
            display: none;
        }
        &.compact #dt-template-preview {
            height: 7;
            min-height: 6;
        }
        &.compact .button-row {
            margin-top: 0;
        }
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
            margin-bottom: 0;
        }
        &.narrow .gallery-header-row {
            layout: vertical;
        }
        &.narrow .gallery-split-panes {
            layout: vertical;
        }
        &.narrow .gallery-packs-pane {
            width: 100%;
            max-height: 6;
            padding-right: 0;
            border-right: none;
        }
        &.narrow .gallery-preview-pane {
            width: 100%;
            padding-left: 0;
        }
        &.narrow .button-row Button {
            padding: 0;
        }
    }
    """

    def __init__(self, settings: Any, defer_rescan: bool = False):
        super().__init__()
        self.settings = settings
        self.defer_rescan = defer_rescan
        self._focused_pack_id: str | None = None
        self._last_badge_state: dict[str, tuple[str, str]] = {}
        self._last_preview_rows_sig: tuple[tuple[str, ...], ...] | None = None

    def _resolve_target_scope(self) -> tuple[Any, str]:
        """Resolve folder-scoped settings view (anchored to ``self.app.base_dir``) and display label."""
        from app.core.rule_scopes import ScopedSettingsView, resolve_scoped_settings

        if isinstance(self.settings, ScopedSettingsView):
            scope_dir = str(self.settings.folder_path or "").strip()
            return self.settings, (
                f"{scope_dir} (Folder Scope)" if scope_dir else "Folder Scope"
            )

        if self.defer_rescan:
            return self.settings, "Global Scope"

        base_dir = ""
        with contextlib.suppress(ScreenStackError, AttributeError):
            raw_base = getattr(self.app, "base_dir", None)
            if raw_base:
                base_dir = str(raw_base).strip()

        if base_dir:
            scoped = resolve_scoped_settings(
                self.settings, base_dir, fallback_to_global=True
            )
            return scoped, f"{base_dir} (Folder Scope)"

        return self.settings, "Global Scope"

    @staticmethod
    def _format_pack_badge(status: str, selected: bool) -> str:
        """Render concise status badge text without hiding installed state."""
        status_map = {
            "active": "Active",
            "staged": "Staged",
            "partial": "Partial",
            "none": "Ready",
        }
        base = status_map.get(status, "Ready")
        if selected and status == "none":
            return "[Selected]"
        if selected:
            return f"[{base} · Selected]"
        return f"[{base}]"

    def _is_stage_disabled(self) -> bool:
        """Return True when new starter rules should be staged disabled for review."""
        try:
            return bool(self.query_one("#chk-gallery-stage-disabled", Checkbox).value)
        except NoMatches:
            return True

    def _get_checked_pack_ids(self) -> list[str]:
        """Return starter template pack IDs currently checked in the gallery."""
        from app.core.rule_templates import get_starter_templates

        checked: list[str] = []
        for pack in get_starter_templates():
            with contextlib.suppress(NoMatches):
                if self.query_one(f"#chk-gallery-{pack.id}", Checkbox).value:
                    checked.append(pack.id)
        return checked

    def _get_preview_pack_ids(self) -> tuple[list[str], bool]:
        """Return ``(pack_ids_to_preview, from_checked_selection)``."""
        from app.core.rule_templates import get_starter_templates

        checked = self._get_checked_pack_ids()
        if checked:
            return checked, True

        templates = get_starter_templates()
        if self._focused_pack_id and any(
            p.id == self._focused_pack_id for p in templates
        ):
            return [self._focused_pack_id], False
        if templates:
            return [templates[0].id], False
        return [], False

    def compose(self) -> ComposeResult:
        """Compose split-pane starter template gallery children."""
        from app.core.rule_templates import (
            get_starter_template_status,
            get_starter_templates,
        )

        templates = get_starter_templates()
        target_settings, scope_label = self._resolve_target_scope()
        if templates and self._focused_pack_id is None:
            self._focused_pack_id = templates[0].id

        with ModalBox(classes="modal-box"):
            yield Heading(
                "Starter Rule Template Gallery",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Vertical(classes="modal-body"):
                with Horizontal(classes="gallery-header-row"):
                    yield Label(
                        f"Target Scope: {scope_label}",
                        id="lbl-gallery-scope",
                        classes="gallery-scope-badge",
                        markup=False,
                    )
                    yield Label(
                        "[SAFE STAGING MODE ACTIVE]",
                        id="lbl-gallery-staging-badge",
                        classes="gallery-staging-badge",
                        markup=False,
                    )

                chk_stage = Checkbox(
                    "Stage new rules disabled for review",
                    value=True,
                    id="chk-gallery-stage-disabled",
                )
                chk_stage.tooltip = "Stage newly applied template rules disabled until reviewed and enabled"
                self._watch_toggle_control(chk_stage, self.on_checkbox_changed)
                yield chk_stage

                with Horizontal(classes="gallery-split-panes"):
                    with Vertical(classes="gallery-packs-pane"):
                        yield Label(
                            f"STARTER PACKS [{len(templates)}]",
                            id="lbl-gallery-packs-header",
                            classes="pane-header",
                            markup=False,
                        )
                        for pack in templates:
                            status = get_starter_template_status(pack, target_settings)
                            with Vertical(classes="template-card"):
                                with Horizontal(classes="template-card-top"):
                                    chk = Checkbox(
                                        f"{pack.icon} {pack.title}",
                                        value=False,
                                        id=f"chk-gallery-{pack.id}",
                                    )
                                    chk.tooltip = pack.description
                                    self._watch_toggle_control(
                                        chk, self.on_checkbox_changed
                                    )
                                    yield chk
                                    badge_text = self._format_pack_badge(status, False)
                                    self._last_badge_state[pack.id] = (
                                        badge_text,
                                        status,
                                    )
                                    yield Label(
                                        badge_text,
                                        id=f"lbl-gallery-status-{pack.id}",
                                        classes=f"pack-badge badge-{status}",
                                        markup=False,
                                    )
                                yield Label(
                                    pack.description,
                                    classes="template-desc",
                                    markup=False,
                                )
                        yield Label(
                            "",
                            id="lbl-gallery-pack-summary",
                            classes="gallery-summary",
                            markup=False,
                        )

                    with Vertical(classes="gallery-preview-pane"):
                        yield Label(
                            "RULE & CONFLICT PREVIEW",
                            id="lbl-gallery-inspector-title",
                            classes="pane-header",
                            markup=False,
                        )
                        dt_preview = DataTable(id="dt-template-preview")
                        dt_preview.tooltip = "Preview starter pack patterns, rule kinds, target folders, notes, and conflicts"
                        yield dt_preview
                        yield Label(
                            "✔ 0 conflicts across previewed rules.",
                            id="lbl-gallery-conflicts",
                            classes="gallery-conflict-bar",
                            markup=False,
                        )

            with Horizontal(classes="button-row"):
                btn_close = Button("Close", id="btn-close-gallery", variant="default")
                btn_close.tooltip = "Close template gallery"
                yield btn_close
                btn_import = Button(
                    "Import External Rules",
                    id="btn-import-rules",
                    variant="primary",
                )
                btn_import.tooltip = "Import Hazel (.hazelrules/.plist), DropIt (.ini/.xml/.json/.dropit), or TagSpaces (taggroup.json) rule files"
                yield btn_import
                btn_export = Button(
                    "Export Rules",
                    id="btn-export-rules",
                    variant="primary",
                )
                btn_export.tooltip = "Export active rules to Sortify JSON, Hazel (.hazelrules), or DropIt (.ini)"
                yield btn_export
                btn_apply = Button(
                    "Apply Selected Templates",
                    id="btn-apply-templates",
                    variant="primary",
                )
                btn_apply.tooltip = "Merge selected template packs into target scope"
                yield btn_apply

    def _refresh_gallery_state(self) -> None:
        """Refresh scope badge, pack status badges, rule preview table, and conflict summary."""
        from app.core.rule_templates import (
            analyze_starter_template_conflicts,
            build_starter_template_preview_rows,
            get_starter_template_by_id,
            get_starter_template_status,
            get_starter_templates,
        )

        target_settings, scope_label = self._resolve_target_scope()
        stage_disabled = self._is_stage_disabled()
        checked_set = set(self._get_checked_pack_ids())

        with contextlib.suppress(NoMatches):
            self.query_one("#lbl-gallery-scope", Label).update(
                f"Target Scope: {scope_label}"
            )

        with contextlib.suppress(NoMatches):
            staging_lbl = self.query_one("#lbl-gallery-staging-badge", Label)
            staging_lbl.update(
                "[SAFE STAGING MODE ACTIVE]"
                if stage_disabled
                else "[IMMEDIATE ACTIVATION]"
            )

        for pack in get_starter_templates():
            status = get_starter_template_status(pack, target_settings)
            badge_text = self._format_pack_badge(status, pack.id in checked_set)
            prev_badge = self._last_badge_state.get(pack.id)
            if prev_badge == (badge_text, status):
                continue
            with contextlib.suppress(NoMatches):
                badge = self.query_one(f"#lbl-gallery-status-{pack.id}", Label)
                if prev_badge is None or prev_badge[0] != badge_text:
                    badge.update(badge_text)
                if prev_badge is None or prev_badge[1] != status:
                    for cls_name in (
                        "badge-active",
                        "badge-staged",
                        "badge-partial",
                        "badge-none",
                    ):
                        badge.remove_class(cls_name)
                    badge.add_class(f"badge-{status}")
                self._last_badge_state[pack.id] = (badge_text, status)

        preview_ids, from_checked = self._get_preview_pack_ids()
        rows = build_starter_template_preview_rows(
            preview_ids,
            target_settings,
            stage_disabled=stage_disabled,
        )
        conflicts = analyze_starter_template_conflicts(target_settings, preview_ids)

        with contextlib.suppress(NoMatches):
            title_lbl = self.query_one("#lbl-gallery-inspector-title", Label)
            if from_checked:
                pack_word = "PACK" if len(preview_ids) == 1 else "PACKS"
                title_lbl.update(
                    f"RULE & CONFLICT PREVIEW — {len(preview_ids)} {pack_word} ({len(rows)} RULES)"
                )
            elif preview_ids:
                focused_pack = get_starter_template_by_id(preview_ids[0])
                p_name = focused_pack.title if focused_pack else preview_ids[0]
                title_lbl.update(
                    f"RULE & CONFLICT PREVIEW — {p_name} ({len(rows)} RULES)"
                )
            else:
                title_lbl.update("RULE & CONFLICT PREVIEW")

        rows_sig = tuple(
            (
                row["pack_id"],
                row["pattern"],
                row["kind"],
                row["target_folder"],
                row["note"],
                row["status"],
            )
            for row in rows
        )
        with contextlib.suppress(NoMatches):
            dt = self.query_one("#dt-template-preview", DataTable)
            if dt.columns and rows_sig != self._last_preview_rows_sig:
                dt.clear()
                for idx, row in enumerate(rows):
                    dt.add_row(
                        row["pattern"],
                        row["kind"],
                        row["target_folder"],
                        row["note"],
                        f"[{row['status']}]",
                        key=f"{row['pack_id']}:{idx}",
                    )
                self._last_preview_rows_sig = rows_sig

        with contextlib.suppress(NoMatches):
            summary_lbl = self.query_one("#lbl-gallery-pack-summary", Label)
            summary_lbl.update(
                f"Presets: {len(checked_set)} | Rules: {len(rows)} | Conf: {len(conflicts)}"
            )

        with contextlib.suppress(NoMatches):
            conf_lbl = self.query_one("#lbl-gallery-conflicts", Label)
            if conflicts:
                sample_idents = ", ".join(c.identifier for c in conflicts[:3])
                conf_lbl.update(
                    f"⚠ {len(conflicts)} conflict(s) ({sample_idents}) — existing custom rules preserved (keep_existing)."
                )
                conf_lbl.add_class("gallery-conflict-warning")
            else:
                conf_lbl.update("✔ 0 conflicts across previewed rules.")
                conf_lbl.remove_class("gallery-conflict-warning")

    def on_mount(self) -> None:
        """Set up preview table columns, populate inspector, and focus initial pack checkbox."""
        super().on_mount()
        from app.core.rule_templates import get_starter_templates

        with contextlib.suppress(NoMatches):
            dt = self.query_one("#dt-template-preview", DataTable)
            dt.cursor_type = "row"
            dt.zebra_stripes = True
            dt.add_column("Pattern", width=12)
            dt.add_column("Kind", width=12)
            dt.add_column("Target Folder", width=14)
            dt.add_column("Note", width=15)
            dt.add_column("Status", width=13)

        templates = get_starter_templates()
        if templates:
            first_id = templates[0].id
            self._focused_pack_id = first_id
            with contextlib.suppress(NoMatches):
                self.query_one(f"#chk-gallery-{first_id}", Checkbox).focus()

        self._refresh_gallery_state()
        self.announce("Opened starter rule template gallery.")

    @on(events.DescendantFocus)
    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        """Update right-pane rule preview when focus moves across starter pack checkboxes."""
        widget_id = getattr(event.widget, "id", None) or ""
        if (
            widget_id.startswith("chk-gallery-")
            and widget_id != "chk-gallery-stage-disabled"
        ):
            pack_id = widget_id[len("chk-gallery-") :]
            if pack_id != self._focused_pack_id:
                self._focused_pack_id = pack_id
                self._refresh_gallery_state()

    @on(Checkbox.Changed)
    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        """Refresh rule preview and announce starter template gallery checkbox changes."""
        if self._should_skip_bubbled_toggle_event(event):
            return
        chk_id = (
            getattr(event.checkbox, "id", None)
            or getattr(event.control, "id", None)
            or ""
        )
        value = bool(event.value)
        if chk_id == "chk-gallery-stage-disabled":
            self._refresh_gallery_state()
            mode = "disabled for review" if value else "enabled immediately"
            self.announce(f"Starter rule staging mode set to {mode}.")
            return

        prefix = ""
        if chk_id.startswith("chk-gallery-"):
            prefix = "chk-gallery-"
        elif chk_id.startswith("chk-template-"):
            prefix = "chk-template-"
        else:
            return

        pack_id = chk_id[len(prefix) :]
        self._focused_pack_id = pack_id
        self._refresh_gallery_state()

        from app.core.rule_templates import get_starter_templates

        for pack in get_starter_templates():
            if pack.id == pack_id:
                state = "selected" if value else "deselected"
                self.announce(f"{pack.title} template pack {state}.")
                break

    @on(Button.Pressed, "#btn-apply-templates")
    def action_apply_templates(self) -> None:
        """Apply or stage selected starter template packs into target scope."""
        from app.core.rule_templates import apply_starter_templates

        selected_pack_ids = self._get_checked_pack_ids()
        stage_disabled = self._is_stage_disabled()
        target_settings, _ = self._resolve_target_scope()

        if selected_pack_ids:
            try:
                apply_starter_templates(
                    target_settings,
                    selected_pack_ids,
                    stage_disabled=stage_disabled,
                )
                verb = "Staged" if stage_disabled else "Applied"
                suffix = " (disabled for review)" if stage_disabled else " to settings"
                msg = f"{verb} {len(selected_pack_ids)} starter rule template pack(s){suffix}."
                self.announce(msg)
                if hasattr(self.app, "notify"):
                    self.app.notify(msg)
                if not self.defer_rescan:
                    scan_fn = getattr(self.app, "action_scan_directory", None)
                    if callable(scan_fn):
                        scan_fn()
            except (
                OSError,
                ValueError,
                TypeError,
                KeyError,
                RuntimeError,
                SortifyBaseError,
            ) as exc:
                err_msg = f"Failed to apply starter rule template pack(s): {exc}"
                self.announce(err_msg)
                if hasattr(self.app, "notify"):
                    self.app.notify(err_msg, severity="error")
        else:
            self.announce("No starter template packs were selected.")

        self.dismiss(None)

    @on(Button.Pressed, "#btn-import-rules")
    def action_import_rules(self) -> None:
        """Open external rule importer modal scoped to the active target settings."""
        target_settings, _ = self._resolve_target_scope()

        def on_import_closed(result: Any | None = None) -> None:
            if result is not None:
                self._last_badge_state.clear()
                self._last_preview_rows_sig = None
                self._refresh_gallery_state()
                if not self.defer_rescan:
                    scan_fn = getattr(self.app, "action_scan_directory", None)
                    if callable(scan_fn):
                        scan_fn()

        self.app.push_screen(RuleImportModal(target_settings), on_import_closed)

    @on(Button.Pressed, "#btn-export-rules")
    def action_export_rules(self) -> None:
        """Open export rules modal scoped to the active target settings."""
        target_settings, _ = self._resolve_target_scope()
        self.app.push_screen(ExportRulesModal(target_settings))

    @on(Button.Pressed, "#btn-close-gallery")
    def action_close(self) -> None:
        """Close template gallery dialog."""
        self.announce("Closed starter rule template gallery.")
        self.dismiss(None)


class ExportRulesModal(_CancelToCloseMixin, ResponsiveModalScreen[Path | None]):
    """Modal screen for exporting active keyword rules and policies to external formats."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-box {
        min-width: 35;
    }
    .field-label {
        margin-top: 1;
        color: $text;
        text-style: bold;
    }
    .status-text {
        color: $accent;
        margin-top: 1;
        text-style: bold;
    }
    .error-text {
        color: $error;
        margin-top: 1;
        text-style: bold;
    }
    .summary-text {
        color: $text;
        background: $panel;
        border: solid $primary-darken-2;
        padding: 0 1;
        margin-top: 1;
        width: 100%;
        height: auto;
    }
    .skipped-callout {
        background: $surface-darken-1;
        border-left: thick $warning;
        border-top: solid $panel-lighten-1;
        border-right: solid $panel-lighten-1;
        border-bottom: solid $panel-lighten-1;
        padding: 0 1;
        margin-top: 1;
        width: 100%;
        height: auto;
        max-height: 8;
    }
    .skipped-callout-header {
        color: $warning;
        text-style: bold;
        width: 100%;
        height: auto;
    }
    .skipped-callout-list {
        color: $text-muted;
        width: 100%;
        height: auto;
    }
    .export-hint {
        color: $text-muted;
        margin-top: 1;
        width: 100%;
        height: auto;
    }
    .input-row {
        height: auto;
        margin-top: 1;
        width: 100%;
    }
    .input-row Input {
        width: 1fr;
    }
    .input-row Button {
        width: auto;
        min-width: 11;
        margin-left: 1;
    }
    Button:focus, Input:focus, Select:focus {
        border: heavy $accent;
        text-style: bold;
    }
    ExportRulesModal {
        &.compact .modal-box, &.narrow .modal-box {
            width: 95%;
        }
        &.compact .field-label,
        &.compact .status-text,
        &.compact .error-text,
        &.compact .summary-text,
        &.compact .skipped-callout,
        &.compact .export-hint,
        &.compact .input-row {
            margin-top: 0;
        }
        &.narrow #btn-browse-export-path {
            min-width: 0;
            padding: 0 1;
        }
    }
    """

    _FORMAT_LABELS = {
        "sortify_json": "Sortify JSON (*.json)",
        "hazel": "Hazel (.hazelrules)",
        "dropit_ini": "DropIt (.ini)",
    }
    _FORMAT_EXTENSIONS = {
        "sortify_json": ".json",
        "hazel": ".hazelrules",
        "dropit_ini": ".ini",
    }

    def __init__(self, settings: Any):
        super().__init__()
        self.settings = settings

    def _resolve_default_export_dir(self) -> Path:
        """Return active workspace directory when available, otherwise user home."""
        app_ref = getattr(self, "app", None)
        base_dir = getattr(app_ref, "base_dir", None) if app_ref is not None else None
        if base_dir:
            raw_base = str(base_dir).strip()
            if raw_base:
                cand = Path(raw_base).expanduser()
                if cand.is_dir():
                    return cand.resolve()
        return Path.home()

    def _default_export_path(self, fmt: str = "sortify_json") -> str:
        """Build a workspace-rooted default export file path for ``fmt``."""
        ext = self._FORMAT_EXTENSIONS.get(fmt, ".json")
        return str(self._resolve_default_export_dir() / f"exported_rules{ext}")

    @staticmethod
    def _format_preflight_summary(plan: Any) -> str:
        """Build a concise human-readable preflight summary from a ``RuleExportPlan``."""
        parts: list[str] = []
        if plan.keyword_count:
            parts.append(f"{plan.keyword_count} keyword")
        if plan.learned_count:
            parts.append(f"{plan.learned_count} learned")
        if plan.extension_count:
            ext_noun = (
                "extension group" if plan.extension_count == 1 else "extension groups"
            )
            parts.append(f"{plan.extension_count} {ext_noun}")
        if plan.policy_count:
            parts.append(f"{plan.policy_count} policy")
        disabled_total = (
            plan.disabled_keyword_count
            + plan.disabled_learned_count
            + plan.disabled_extension_count
        )
        if disabled_total:
            parts.append(f"{disabled_total} disabled")
        if plan.folder_scope_count:
            scope_noun = "scope" if plan.folder_scope_count == 1 else "scopes"
            parts.append(f"{plan.folder_scope_count} folder {scope_noun}")

        rule_noun = "rule" if plan.written_count == 1 else "rules"
        breakdown = f" ({', '.join(parts)})" if parts else ""
        if plan.target_format == "sortify_json":
            return f"Will write {plan.written_count} {rule_noun}{breakdown}."
        if plan.skipped_count > 0:
            skip_noun = "rule" if plan.skipped_count == 1 else "rules"
            return (
                f"Will write {plan.written_count} active {rule_noun}{breakdown} "
                f"and skip {plan.skipped_count} {skip_noun}."
            )
        return f"Will write {plan.written_count} active {rule_noun}{breakdown}."

    def _compute_export_plan(self, fmt: str) -> Any:
        """Compute a ``RuleExportPlan`` for ``fmt`` without writing to disk."""
        from app.core.rule_templates import plan_rule_export

        return plan_rule_export(self.settings, fmt)

    def _refresh_preflight_display(self, fmt: str) -> Any:
        """Refresh preflight summary, skipped-rules callout, helper hint, and primary button."""
        plan = self._compute_export_plan(fmt)
        fmt_label = self._FORMAT_LABELS.get(fmt, fmt)

        with contextlib.suppress(NoMatches):
            self.query_one("#lbl-export-summary", Label).update(
                self._format_preflight_summary(plan)
            )

        with contextlib.suppress(NoMatches):
            skipped_box = self.query_one("#export-skipped-box", VerticalScroll)
            if plan.skipped_count > 0:
                skipped_box.display = True
                self.query_one("#lbl-export-skipped-header", Label).update(
                    f"⚠ Skipped for {fmt_label} — fail-closed safety"
                )
                rows = [
                    f"✕ {item.label} — Skipped: {item.reason}"
                    for item in plan.skipped_rules
                ]
                self.query_one("#lbl-export-skipped-list", Static).update(
                    "\n".join(rows)
                )
            else:
                skipped_box.display = False
                self.query_one("#lbl-export-skipped-list", Static).update("")

        with contextlib.suppress(NoMatches):
            hint_lbl = self.query_one("#lbl-export-hint", Label)
            hint_lbl.display = fmt != "sortify_json"

        with contextlib.suppress(NoMatches):
            btn = self.query_one("#btn-do-export", Button)
            rule_noun = "Rule" if plan.written_count == 1 else "Rules"
            btn.label = f"Export {plan.written_count} {rule_noun}"

        return plan

    def compose(self) -> ComposeResult:
        """Compose export rules modal children."""
        initial_plan = self._compute_export_plan("sortify_json")
        initial_noun = "Rule" if initial_plan.written_count == 1 else "Rules"

        with ModalBox(classes="modal-box"):
            yield Heading(
                "Export Active Rules",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Vertical(classes="modal-body"):
                yield Label("Export Format:", classes="field-label")
                yield Select(
                    [
                        ("Sortify JSON (*.json)", "sortify_json"),
                        ("Hazel Rules (*.hazelrules)", "hazel"),
                        ("DropIt Configuration (*.ini)", "dropit_ini"),
                    ],
                    value="sortify_json",
                    id="select-export-format",
                    allow_blank=False,
                )

                yield Label(
                    self._format_preflight_summary(initial_plan),
                    id="lbl-export-summary",
                    classes="summary-text",
                )

                skipped_box = VerticalScroll(
                    Label(
                        "",
                        id="lbl-export-skipped-header",
                        classes="skipped-callout-header",
                    ),
                    Static(
                        "",
                        id="lbl-export-skipped-list",
                        classes="skipped-callout-list",
                    ),
                    id="export-skipped-box",
                    classes="skipped-callout",
                )
                skipped_box.display = False
                yield skipped_box

                yield Label("Destination File Path:", classes="field-label")
                default_export_path = self._default_export_path("sortify_json")
                with Horizontal(classes="input-row"):
                    yield Input(
                        placeholder=default_export_path,
                        value=default_export_path,
                        id="input-export-path",
                    )
                    btn_browse_export = Button(
                        "Browse...",
                        id="btn-browse-export-path",
                        variant="default",
                    )
                    btn_browse_export.tooltip = (
                        "Choose destination file path using the native Save-As dialog"
                    )
                    yield btn_browse_export

                hint_lbl = Label(
                    "Need a lossless full backup? Switch format to Sortify JSON (*.json).",
                    id="lbl-export-hint",
                    classes="export-hint",
                )
                hint_lbl.display = False
                yield hint_lbl

                yield Label(
                    "",
                    id="lbl-export-status",
                    classes="status-text",
                )

            with Horizontal(classes="button-row"):
                btn_cancel = Button("Cancel", id="btn-cancel-export", variant="default")
                btn_cancel.tooltip = "Close export dialog without saving"
                yield btn_cancel

                btn_export = Button(
                    f"Export {initial_plan.written_count} {initial_noun}",
                    id="btn-do-export",
                    variant="primary",
                )
                btn_export.tooltip = "Export active rules to destination path"
                yield btn_export

    def on_mount(self) -> None:
        """Focus initial widget on mount and emit accessibility announcement."""
        super().on_mount()
        self._refresh_preflight_display("sortify_json")
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            self.query_one("#input-export-path", Input).focus()
        self.announce("Opened export rules modal.")

    @on(Select.Changed, "#select-export-format")
    def on_format_changed(self, event: Select.Changed) -> None:
        """Update destination filename, preflight counts, and skipped-rules callout on format change."""
        if _is_select_blank(event.value):
            return
        fmt = str(event.value)
        ext_map = self._FORMAT_EXTENSIONS
        new_ext = ext_map.get(fmt, ".json")
        fmt_label = self._FORMAT_LABELS.get(fmt, fmt)
        plan = self._refresh_preflight_display(fmt)
        if plan.skipped_count > 0:
            self.announce(
                f"Selected export format: {fmt_label}. Will write {plan.written_count} and skip {plan.skipped_count}."
            )
        else:
            self.announce(
                f"Selected export format: {fmt_label}. Will write {plan.written_count}."
            )

        with contextlib.suppress(NoMatches):
            inp = self.query_one("#input-export-path", Input)
            val = inp.value.strip()
            if val:
                p = Path(val)
                if p.suffix.lower() in (".json", ".hazelrules", ".ini"):
                    inp.value = str(p.with_suffix(new_ext))
                else:
                    inp.value = f"{val}{new_ext}"
            else:
                inp.value = self._default_export_path(fmt)
            inp.placeholder = self._default_export_path(fmt)

    @on(Button.Pressed, "#btn-browse-export-path")
    def action_browse_export_path(self) -> None:
        """Open native OS Save-As dialog to pick an export destination path."""
        fmt = "sortify_json"
        with contextlib.suppress(NoMatches):
            sel_val = self.query_one("#select-export-format", Select).value
            if not _is_select_blank(sel_val):
                fmt = str(sel_val)

        ext = self._FORMAT_EXTENSIONS.get(fmt, ".json")
        initial_dir = str(self._resolve_default_export_dir())
        default_filename = f"exported_rules{ext}"

        with contextlib.suppress(NoMatches):
            raw_val = self.query_one("#input-export-path", Input).value.strip()
            if raw_val:
                cand = Path(raw_val).expanduser()
                if cand.is_dir():
                    initial_dir = str(cand)
                else:
                    if cand.name:
                        default_filename = cand.name
                    if cand.parent.exists() and cand.parent.is_dir():
                        initial_dir = str(cand.parent)

        self._browse_export_path_worker(initial_dir, default_filename, ext)

    @work(thread=True)
    def _browse_export_path_worker(
        self,
        initial_dir: str | None,
        default_filename: str,
        ext: str,
    ) -> None:
        """Launch native Save-As file picker on a worker thread without blocking the TUI."""
        from app.core.native_dialog import (
            NativeDialogError,
            select_native_save_file,
        )

        try:
            selected = select_native_save_file(
                initial_dir=initial_dir,
                default_filename=default_filename,
                title="Export Active Rules",
                extensions=(ext,),
            )
        except (NativeDialogError, OSError, RuntimeError, ValueError) as exc:
            self.app.call_from_thread(self._handle_export_browse_fallback, str(exc))
            return

        if selected:
            self.app.call_from_thread(self._apply_selected_export_path, selected)
        else:
            self.app.call_from_thread(self.announce, "Export file selection cancelled.")

    def _apply_selected_export_path(self, selected_path: str) -> None:
        """Populate selected Save-As path into the export destination input."""
        with contextlib.suppress(NoMatches):
            inp = self.query_one("#input-export-path", Input)
            inp.value = selected_path
            lbl_status = self.query_one("#lbl-export-status", Label)
            lbl_status.update("")
            lbl_status.remove_class("error-text")
            lbl_status.add_class("status-text")
        self.announce(f"Selected export destination: {selected_path}")

    def _handle_export_browse_fallback(self, reason: str) -> None:
        """Fall back to manual path input when native Save-As dialog is unavailable."""
        msg = (
            f"Native Save-As picker unavailable ({reason}). "
            "Please enter the destination file path manually."
        )
        with contextlib.suppress(NoMatches):
            lbl_status = self.query_one("#lbl-export-status", Label)
            lbl_status.update(msg)
            lbl_status.remove_class("error-text")
            lbl_status.add_class("status-text")
            self.query_one("#input-export-path", Input).focus()
        self.announce(msg)

    @on(Button.Pressed, "#btn-do-export")
    @on(Input.Submitted, "#input-export-path")
    def action_export(self) -> None:
        """Export active rules to selected format and path."""
        from app.core.rule_templates import export_active_rules

        path_str = self.query_one("#input-export-path", Input).value.strip()
        lbl_status = self.query_one("#lbl-export-status", Label)

        if not path_str:
            err_msg = "Please provide a valid destination file path."
            lbl_status.update(err_msg)
            lbl_status.remove_class("status-text")
            lbl_status.add_class("error-text")
            self.announce(err_msg)
            if hasattr(self.app, "notify"):
                self.app.notify(err_msg, severity="error")
            return

        fmt = "sortify_json"
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            sel_val = self.query_one("#select-export-format", Select).value
            if not _is_select_blank(sel_val):
                fmt = str(sel_val)

        try:
            plan = self._compute_export_plan(fmt)
            saved_path = export_active_rules(self.settings, fmt, path_str)
            if plan.skipped_count > 0:
                success_msg = (
                    f"Successfully exported active rules "
                    f"({plan.written_count} written, {plan.skipped_count} skipped) "
                    f"to {saved_path}"
                )
            else:
                success_msg = (
                    f"Successfully exported active rules "
                    f"({plan.written_count} written) to {saved_path}"
                )
            lbl_status.update(success_msg)
            lbl_status.remove_class("error-text")
            lbl_status.add_class("status-text")
            self.announce(success_msg)
            if hasattr(self.app, "notify"):
                self.app.notify(success_msg)
            self.dismiss(saved_path)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            RuntimeError,
            SortifyBaseError,
        ) as exc:
            err_msg = f"Failed to export rules: {exc}"
            lbl_status.update(err_msg)
            lbl_status.remove_class("status-text")
            lbl_status.add_class("error-text")
            self.announce(err_msg)
            if hasattr(self.app, "notify"):
                self.app.notify(err_msg, severity="error")

    @on(Button.Pressed, "#btn-cancel-export")
    def action_close(self) -> None:
        """Close export modal without changes."""
        self.announce("Closed export rules modal.")
        self.dismiss(None)


class RuleImportModal(_CancelToCloseMixin, ResponsiveModalScreen[Any | None]):
    """Modal screen for selecting, inspecting, and merging external rules (Hazel, DropIt & TagSpaces)."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding(
            "space",
            "cycle_conflict_resolution",
            "Cycle conflict resolution",
            show=False,
        ),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-box {
        max-width: 112;
        min-width: 35;
        max-height: 92%;
    }
    .input-row {
        width: 100%;
        margin-top: 0;
        margin-bottom: 1;
        height: auto;
        align: left middle;
    }
    #input-rule-file-path {
        width: 1fr;
        margin-right: 1;
    }
    #btn-browse-rule-file {
        width: auto;
        min-width: 11;
        margin-right: 1;
    }
    #btn-parse-rule-file {
        width: auto;
        min-width: 12;
    }
    #chk-import-disabled {
        height: auto;
        border: none;
        padding: 0;
        margin-top: 0;
        margin-bottom: 0;
    }
    #row-bulk-strategy {
        margin-top: 0;
        margin-bottom: 0;
    }
    #lbl-conflict-header {
        margin-top: 0;
    }
    #select-bulk-conflict-strategy {
        width: 1fr;
    }
    .preview-card {
        margin-top: 1;
        margin-bottom: 1;
        padding: 0 1;
        border: solid $accent;
        height: auto;
    }
    RuleImportModal TabbedContent {
        height: auto;
        min-height: 8;
    }
    RuleImportModal ContentSwitcher {
        height: auto;
    }
    RuleImportModal TabPane {
        height: auto;
        padding: 0 1;
    }
    #dt-imported-keywords,
    #dt-imported-policies,
    #dt-imported-extensions,
    #dt-imported-scopes,
    #dt-rule-conflicts {
        width: 100%;
        height: auto;
        min-height: 5;
        max-height: 10;
    }
    .warning-text {
        color: $warning;
        margin-top: 1;
    }
    .status-text {
        color: $accent;
        margin-top: 1;
        text-style: bold;
    }
    .button-row Button {
        min-width: 10;
        margin-left: 1;
    }
    Button:focus, Input:focus, Checkbox:focus {
        border: heavy $accent;
        text-style: bold;
    }
    RuleImportModal {
        &.compact .modal-title {
            margin-bottom: 0;
        }
        &.compact .input-row {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact .preview-card {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact TabPane {
            padding: 0;
        }
        &.compact .status-text, &.compact .warning-text {
            margin-top: 0;
        }
        &.compact .button-row {
            margin-top: 0;
        }
        &.narrow #btn-browse-rule-file,
        &.narrow #btn-parse-rule-file {
            min-width: 0;
            padding: 0 1;
        }
        &.narrow .button-row Button {
            min-width: 0;
            padding: 0 1;
        }
    }
    """

    def __init__(self, settings: Any):
        super().__init__()
        self.settings = settings
        self.current_result: Any | None = None
        self.conflicts: list[Any] = []
        self.conflict_resolutions: dict[str, str] = {}
        self.import_disabled: bool = True
        self._auto_setting_import_disabled: bool = False

    def compose(self) -> ComposeResult:
        """Compose rule import modal children."""
        with ModalBox(classes="modal-box"):
            yield Heading(
                "Import External Rules",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Vertical(classes="modal-body"):
                yield Label(
                    "Select a Hazel (.hazelrules/.plist), DropIt (.ini/.xml/.json/.dropit), Organize (.yaml/.yml), TagSpaces (taggroup.json), or Sortify JSON file to import:"
                )

                with Horizontal(classes="input-row"):
                    yield Input(
                        placeholder="/path/to/rules.hazelrules, profile.ini/xml/json/dropit, organize.yaml/yml, or taggroup.json",
                        id="input-rule-file-path",
                    )
                    btn_browse = Button(
                        "Browse...", id="btn-browse-rule-file", variant="default"
                    )
                    btn_browse.tooltip = "Select a rule file (.hazelrules, .plist, .ini, .xml, .json, .dropit, .yaml, .yml) using the native file dialog"
                    yield btn_browse
                    btn_parse = Button(
                        "Parse File", id="btn-parse-rule-file", variant="primary"
                    )
                    btn_parse.tooltip = "Parse selected rule file and display preview"
                    yield btn_parse

                chk_disabled = Checkbox(
                    "Import new rules disabled for review",
                    value=True,
                    id="chk-import-disabled",
                )
                chk_disabled.tooltip = (
                    "Stage newly imported rules disabled until reviewed and enabled"
                )
                yield chk_disabled

                yield Label(
                    "Browse or enter a file path and click 'Parse File' to preview extracted rules.",
                    id="lbl-import-status",
                    classes="status-text",
                )

                with Vertical(id="container-rule-preview", classes="preview-card"):
                    with TabbedContent(
                        initial="tab-import-keywords", id="tabs-rule-preview"
                    ):
                        with TabPane("Keywords (0)", id="tab-import-keywords"):
                            yield DataTable(id="dt-imported-keywords")
                        with TabPane("Policies (0)", id="tab-import-policies"):
                            yield DataTable(id="dt-imported-policies")
                        with TabPane("Extensions (0)", id="tab-import-extensions"):
                            yield DataTable(id="dt-imported-extensions")
                        with TabPane("Folder Scopes (0)", id="tab-import-scopes"):
                            yield DataTable(id="dt-imported-scopes")
                        with TabPane("Conflicts (0)", id="tab-import-conflicts"):
                            with Vertical(id="container-conflicts-section"):
                                yield Label(
                                    "Detected Rule Conflicts",
                                    classes="warning-text",
                                    id="lbl-conflict-header",
                                )
                                with Horizontal(
                                    classes="input-row", id="row-bulk-strategy"
                                ):
                                    yield Label("Bulk Resolution Strategy: ")
                                    yield Select(
                                        [
                                            (
                                                "Keep Existing (Skip Conflicts)",
                                                "keep_existing",
                                            ),
                                            ("Overwrite Existing Rules", "overwrite"),
                                            (
                                                "Skip Conflicting Rules",
                                                "skip_conflicting",
                                            ),
                                        ],
                                        value="keep_existing",
                                        id="select-bulk-conflict-strategy",
                                        allow_blank=False,
                                    )
                                yield Label(
                                    "Click or press Space/Enter on a row to cycle individual resolution."
                                )
                                yield DataTable(id="dt-rule-conflicts")

                    yield Vertical(id="container-import-warnings")

            with Horizontal(classes="button-row"):
                btn_close = Button("Cancel", id="btn-close-importer", variant="default")
                btn_close.tooltip = "Close import dialog"
                yield btn_close

                btn_merge = Button(
                    "Merge Rules into Settings",
                    id="btn-merge-imported-rules",
                    variant="primary",
                    disabled=True,
                )
                btn_merge.tooltip = "Safely merge extracted rules into settings according to resolution choices"
                yield btn_merge

    def on_mount(self) -> None:
        """Focus initial input field on mount and set up preview tables."""
        super().on_mount()
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            self.query_one("#input-rule-file-path", Input).focus()
            dt_kw = self.query_one("#dt-imported-keywords", DataTable)
            dt_kw.cursor_type = "row"
            dt_kw.add_columns("Keyword", "Target Path")

            dt_pol = self.query_one("#dt-imported-policies", DataTable)
            dt_pol.cursor_type = "row"
            dt_pol.add_columns(
                "Type",
                "Expression / Pattern",
                "Target Path",
                "Rename Pattern",
                "Priority",
            )

            dt_ext = self.query_one("#dt-imported-extensions", DataTable)
            dt_ext.cursor_type = "row"
            dt_ext.add_columns("Extension", "Target Folder", "Status")

            dt_scopes = self.query_one("#dt-imported-scopes", DataTable)
            dt_scopes.cursor_type = "row"
            dt_scopes.add_columns(
                "Scope Path",
                "Keywords",
                "Policies",
                "Extensions",
                "Learned",
            )

            dt_conf = self.query_one("#dt-rule-conflicts", DataTable)
            dt_conf.cursor_type = "row"
            dt_conf.add_columns(
                "Rule Type",
                "Identifier",
                "Existing Path",
                "Imported Path",
                "Resolution",
            )
        self.announce("Opened external rule importer modal.")

    def _format_resolution_label(self, strategy: str) -> str:
        """Format resolution strategy code for table display."""
        if strategy == "overwrite":
            return "Overwrite"
        elif strategy == "skip_conflicting":
            return "Skip Conflicting"
        return "Keep Existing"

    def _rebuild_conflict_table(self, *, bulk_strategy: str | None = None) -> None:
        """Optionally apply a bulk strategy and rebuild the conflict resolution table."""
        from app.core.rule_importers import conflict_resolution_key

        if bulk_strategy is not None:
            for conflict in self.conflicts:
                conflict.resolution = bulk_strategy
                comp_key = conflict_resolution_key(
                    conflict.rule_type, conflict.identifier
                )
                self.conflict_resolutions[comp_key] = bulk_strategy

        try:
            dt_conf = self.query_one("#dt-rule-conflicts", DataTable)
        except NoMatches:
            return

        prev_row = dt_conf.cursor_row if dt_conf.row_count > 0 else 0
        dt_conf.clear()
        for conflict in self.conflicts:
            comp_key = conflict_resolution_key(conflict.rule_type, conflict.identifier)
            res_strategy = self.conflict_resolutions.get(
                comp_key,
                self.conflict_resolutions.get(conflict.identifier, conflict.resolution),
            )
            dt_conf.add_row(
                conflict.rule_type.capitalize(),
                conflict.identifier,
                conflict.existing_target,
                conflict.imported_target,
                self._format_resolution_label(res_strategy),
                key=comp_key,
            )
        if dt_conf.row_count > 0:
            dt_conf.move_cursor(
                row=max(0, min(prev_row, dt_conf.row_count - 1)),
                animate=False,
            )

    @on(Checkbox.Changed, "#chk-import-disabled")
    def _on_import_disabled_changed(self, event: Checkbox.Changed) -> None:
        """Toggle whether newly imported rules are staged disabled for review."""
        self.import_disabled = bool(event.value)
        if self._auto_setting_import_disabled:
            return
        mode_text = (
            "disabled for review" if self.import_disabled else "enabled immediately"
        )
        self.announce(f"New imported rules will be staged {mode_text}.")

    @on(Button.Pressed, "#btn-browse-rule-file")
    def action_browse_file(self) -> None:
        """Open native OS file picker to select an external rule package."""
        initial_dir: str | None = None
        with contextlib.suppress(*_UI_QUERY_ERRORS, OSError, ValueError):
            raw_val = self.query_one("#input-rule-file-path", Input).value.strip()
            if raw_val:
                cand = Path(raw_val).expanduser()
                parent = cand if cand.is_dir() else cand.parent
                if parent.exists():
                    initial_dir = str(parent)
        if not initial_dir:
            base_dir = getattr(self.app, "base_dir", None)
            if base_dir and Path(str(base_dir)).exists():
                initial_dir = str(base_dir)
        self._browse_rule_file_worker(initial_dir)

    @work(thread=True)
    def _browse_rule_file_worker(self, initial_dir: str | None) -> None:
        """Launch native file picker on a worker thread without blocking the TUI."""
        from app.core.native_dialog import (
            RULE_IMPORT_EXTENSIONS,
            NativeDialogError,
            select_native_file,
        )

        try:
            selected = select_native_file(
                initial_dir=initial_dir,
                title="Select Rule File to Import",
                extensions=RULE_IMPORT_EXTENSIONS,
            )
        except (
            NativeDialogError,
            OSError,
            RuntimeError,
            ValueError,
            ImportError,
            AttributeError,
        ) as exc:
            self.app.call_from_thread(self._handle_browse_fallback, str(exc))
            return

        if selected:
            self.app.call_from_thread(self._apply_selected_rule_file, selected)
        else:
            self.app.call_from_thread(self.announce, "Rule file selection cancelled.")

    def _apply_selected_rule_file(self, selected_path: str) -> None:
        """Populate selected rule file path into input and parse preview."""
        try:
            inp = self.query_one("#input-rule-file-path", Input)
            inp.value = selected_path
        except _UI_QUERY_ERRORS:
            return
        self.announce(f"Selected rule file: {selected_path}")
        self.action_parse_file()

    def _handle_browse_fallback(self, reason: str) -> None:
        """Fall back to manual path input when native file dialog is unavailable."""
        msg = (
            f"Native file picker unavailable ({reason}). "
            "Please enter the rule file path manually."
        )
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            self.query_one("#lbl-import-status", Label).update(msg)
            self.query_one("#input-rule-file-path", Input).focus()
        self.announce(msg)

    @on(Button.Pressed, "#btn-parse-rule-file")
    @on(Input.Submitted, "#input-rule-file-path")
    def action_parse_file(self) -> None:
        """Parse external rule package and render preview tables."""
        path_str = self.query_one("#input-rule-file-path", Input).value.strip()
        lbl_status = self.query_one("#lbl-import-status", Label)

        if not path_str:
            lbl_status.update("Please enter a valid rule file path.")
            self.announce("Please enter a valid rule file path.")
            return

        p = Path(path_str).expanduser()
        if not p.exists():
            lbl_status.update(f"File not found: '{path_str}'")
            self.announce(f"File not found: '{path_str}'")
            return

        try:
            from app.core.rule_importers import (
                RuleConflictAnalyzer,
                conflict_resolution_key,
                get_rule_importer,
            )

            importer = get_rule_importer(p)
            self.current_result = importer.parse_file(p)
            self.conflicts = RuleConflictAnalyzer.analyze(
                self.current_result, self.settings
            )
            self.conflict_resolutions = {
                conflict_resolution_key(c.rule_type, c.identifier): c.resolution
                for c in self.conflicts
            }
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            RuntimeError,
            SortifyBaseError,
        ) as exc:
            lbl_status.update(f"Error parsing rule package: {exc}")
            self.announce(f"Error parsing rule package: {exc}")
            return

        res = self.current_result
        preserve_native = bool(getattr(res, "preserve_states", False))
        desired_chk = not preserve_native
        for chk in self.query("#chk-import-disabled").results(Checkbox):
            if chk.value != desired_chk:
                self._auto_setting_import_disabled = True
                try:
                    chk.value = desired_chk
                finally:
                    self._auto_setting_import_disabled = False
            self.import_disabled = desired_chk

        dt_kw = self.query_one("#dt-imported-keywords", DataTable)
        dt_pol = self.query_one("#dt-imported-policies", DataTable)
        dt_ext = self.query_one("#dt-imported-extensions", DataTable)
        dt_scopes = self.query_one("#dt-imported-scopes", DataTable)
        btn_merge = self.query_one("#btn-merge-imported-rules", Button)

        dt_kw.clear()
        dt_pol.clear()
        dt_ext.clear()
        dt_scopes.clear()

        for kw, target_dir in res.keyword_rules.items():
            dt_kw.add_row(kw, target_dir)
        for kw, target_dir in (
            getattr(res, "disabled_keyword_rules", {}) or {}
        ).items():
            dt_kw.add_row(f"{kw} [disabled]", target_dir)
        for kw, target_dir in (getattr(res, "learned_rules", {}) or {}).items():
            dt_kw.add_row(f"{kw} [learned]", target_dir)
        for kw, target_dir in (
            getattr(res, "disabled_learned_rules", {}) or {}
        ).items():
            dt_kw.add_row(f"{kw} [learned, disabled]", target_dir)

        for pol in res.policies:
            pol_type_label = _format_policy_type_badge(pol)
            dt_pol.add_row(
                pol_type_label,
                pol.get("expression", ""),
                pol.get("target_path", ""),
                str(pol.get("rename_pattern") or ""),
                str(pol.get("priority", 75)),
            )

        def _append_ext_rows(ext_map: Any, status_label: str) -> None:
            if not isinstance(ext_map, dict):
                return
            for raw_k, raw_v in ext_map.items():
                k_clean = str(raw_k).strip()
                if not k_clean:
                    continue
                if isinstance(raw_v, (list, tuple, set)):
                    for item in raw_v:
                        ext_clean = str(item).strip().lstrip("*.").lstrip(".").lower()
                        if ext_clean:
                            dt_ext.add_row(f".{ext_clean}", k_clean, status_label)
                elif isinstance(raw_v, str):
                    target_clean = raw_v.strip()
                    ext_clean = k_clean.lstrip("*.").lstrip(".").lower()
                    if target_clean and ext_clean:
                        dt_ext.add_row(f".{ext_clean}", target_clean, status_label)

        _append_ext_rows(getattr(res, "extension_categories", {}) or {}, "Enabled")
        _append_ext_rows(
            getattr(res, "disabled_extension_categories", {}) or {}, "Disabled"
        )

        def _count_ext_entries(ext_map: Any) -> int:
            if not isinstance(ext_map, dict):
                return 0
            count = 0
            for raw_k, raw_v in ext_map.items():
                if not str(raw_k).strip():
                    continue
                if isinstance(raw_v, (list, tuple, set)):
                    count += sum(
                        1
                        for item in raw_v
                        if str(item).strip().lstrip("*.").lstrip(".")
                    )
                elif isinstance(raw_v, str) and raw_v.strip():
                    count += 1
            return count

        for scope_dir, scope_payload in (
            getattr(res, "folder_rule_scopes", {}) or {}
        ).items():
            if not isinstance(scope_payload, dict):
                continue
            s_kw_cnt = len(scope_payload.get("KEYWORD_RULES") or {}) + len(
                scope_payload.get("DISABLED_KEYWORD_RULES") or {}
            )
            s_pol_cnt = len(scope_payload.get("POLICIES") or [])
            s_ext_cnt = _count_ext_entries(
                scope_payload.get("EXTENSION_CATEGORIES") or {}
            ) + _count_ext_entries(
                scope_payload.get("DISABLED_EXTENSION_CATEGORIES") or {}
            )
            s_learned_cnt = len(scope_payload.get("LEARNED_RULES") or {}) + len(
                scope_payload.get("DISABLED_LEARNED_RULES") or {}
            )
            dt_scopes.add_row(
                str(scope_dir),
                str(s_kw_cnt),
                str(s_pol_cnt),
                str(s_ext_cnt),
                str(s_learned_cnt),
            )

        bulk_strategy = "keep_existing"
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            val = self.query_one("#select-bulk-conflict-strategy", Select).value
            if not _is_select_blank(val):
                bulk_strategy = str(val)

        self._rebuild_conflict_table(bulk_strategy=bulk_strategy)

        warn_container = self.query_one("#container-import-warnings", Vertical)
        warn_container.remove_children()
        for warn in res.warnings:
            warn_container.mount(Label(f"⚠️ {warn}", classes="warning-text"))

        kw_count = dt_kw.row_count
        pol_count = dt_pol.row_count
        ext_count = dt_ext.row_count
        scope_count = dt_scopes.row_count
        conflict_count = len(self.conflicts)
        warning_count = len(res.warnings)

        try:
            tabs = self.query_one("#tabs-rule-preview", TabbedContent)
            tabs.get_tab("tab-import-keywords").label = f"Keywords ({kw_count})"
            tabs.get_tab("tab-import-policies").label = f"Policies ({pol_count})"
            tabs.get_tab("tab-import-extensions").label = f"Extensions ({ext_count})"
            tabs.get_tab("tab-import-scopes").label = f"Folder Scopes ({scope_count})"
            tabs.get_tab("tab-import-conflicts").label = f"Conflicts ({conflict_count})"
            active_tab = "tab-import-keywords"
            for tab_id, count in (
                ("tab-import-conflicts", conflict_count),
                ("tab-import-keywords", kw_count),
                ("tab-import-policies", pol_count),
                ("tab-import-extensions", ext_count),
                ("tab-import-scopes", scope_count),
            ):
                if count > 0:
                    active_tab = tab_id
                    break
            tabs.active = active_tab
        except NoMatches:
            pass

        def _plural(count: int, singular: str, plural: str) -> str:
            return f"{count} {singular if count == 1 else plural}"

        total_rules = kw_count + pol_count + ext_count + scope_count
        lbl_status.update(
            f"Parsed {res.source_format}: "
            f"{_plural(kw_count, 'keyword rule', 'keyword rules')}, "
            f"{_plural(pol_count, 'policy', 'policies')}, "
            f"{_plural(ext_count, 'extension category', 'extension categories')}, "
            f"{_plural(scope_count, 'folder scope', 'folder scopes')}, "
            f"{_plural(conflict_count, 'conflict', 'conflicts')}, "
            f"{_plural(warning_count, 'warning', 'warnings')}."
        )

        if total_rules > 0:
            btn_merge.disabled = False
            btn_merge.focus()
        else:
            btn_merge.disabled = True

        self.announce(
            f"Parsed {res.source_format}: {total_rules} rules extracted ({len(self.conflicts)} conflicts)."
        )

    @on(Select.Changed, "#select-bulk-conflict-strategy")
    def _on_bulk_strategy_changed(self, event: Select.Changed) -> None:
        """Apply bulk conflict resolution strategy across all detected conflicts."""
        if _is_select_blank(event.value):
            return
        new_strategy = str(event.value)
        self._rebuild_conflict_table(bulk_strategy=new_strategy)
        self.announce(
            f"Updated bulk resolution strategy to: {self._format_resolution_label(new_strategy)}"
        )

    def _cycle_conflict_resolution_by_key(self, row_key: str) -> None:
        """Cycle the resolution strategy for the conflict identified by row_key."""
        from app.core.rule_importers import conflict_resolution_key

        conflict = next(
            (
                c
                for c in self.conflicts
                if conflict_resolution_key(c.rule_type, c.identifier) == row_key
            ),
            None,
        )
        if not conflict:
            conflict = next(
                (c for c in self.conflicts if c.identifier == row_key), None
            )
        if not conflict:
            return

        comp_key = conflict_resolution_key(conflict.rule_type, conflict.identifier)
        cycle_map = {
            "keep_existing": "overwrite",
            "overwrite": "skip_conflicting",
            "skip_conflicting": "keep_existing",
        }
        current_res = self.conflict_resolutions.get(
            comp_key,
            self.conflict_resolutions.get(conflict.identifier, conflict.resolution),
        )
        new_res = cycle_map.get(current_res, "keep_existing")

        conflict.resolution = new_res
        self.conflict_resolutions[comp_key] = new_res

        self._rebuild_conflict_table()

        self.announce(
            f"Set resolution for {conflict.rule_type} '{conflict.identifier}' to {self._format_resolution_label(new_res)}."
        )

    def action_cycle_conflict_resolution(self) -> None:
        """Cycle conflict resolution strategy when Space is pressed on the conflicts table."""
        focused = self.focused
        if not isinstance(focused, DataTable) or focused.id != "dt-rule-conflicts":
            return
        if focused.row_count <= 0:
            return
        coord = focused.cursor_coordinate
        if not focused.is_valid_coordinate(coord):
            return
        rk = focused.coordinate_to_cell_key(coord).row_key
        if rk and rk.value:
            self._cycle_conflict_resolution_by_key(str(rk.value))

    @on(DataTable.RowSelected, "#dt-rule-conflicts")
    @on(DataTable.CellSelected, "#dt-rule-conflicts")
    def _on_conflict_selected(
        self, event: DataTable.RowSelected | DataTable.CellSelected | Any
    ) -> None:
        """Cycle resolution strategy for the selected conflict row."""
        row_key = None
        rk_attr = getattr(event, "row_key", None)
        if rk_attr is not None and getattr(rk_attr, "value", None):
            row_key = str(rk_attr.value)
        elif (coord := getattr(event, "coordinate", None)) is not None:
            with contextlib.suppress(
                *_UI_QUERY_ERRORS, KeyError, IndexError, ValueError, AttributeError
            ):
                dt_conf = self.query_one("#dt-rule-conflicts", DataTable)
                rk = dt_conf.coordinate_to_cell_key(coord).row_key
                if rk and rk.value:
                    row_key = str(rk.value)

        if not row_key:
            return

        self._cycle_conflict_resolution_by_key(row_key)

    @on(Button.Pressed, "#btn-merge-imported-rules")
    def action_merge_rules(self) -> None:
        """Merge parsed rules into settings and close modal."""
        if not self.current_result:
            with contextlib.suppress(*_UI_QUERY_ERRORS):
                self.dismiss(None)
            return

        bulk_strategy = "keep_existing"
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            val = self.query_one("#select-bulk-conflict-strategy", Select).value
            if not _is_select_blank(val):
                bulk_strategy = str(val)

        stage_disabled = self.import_disabled
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            stage_disabled = bool(
                self.query_one("#chk-import-disabled", Checkbox).value
            )
            self.import_disabled = stage_disabled

        preserve_native = bool(getattr(self.current_result, "preserve_states", False))
        effective_import_disabled: bool | None
        if stage_disabled:
            effective_import_disabled = True
            force_enable = False
        elif preserve_native:
            effective_import_disabled = None
            force_enable = False
        else:
            effective_import_disabled = False
            force_enable = True

        try:
            new_kw, new_pol = self.current_result.merge_into_settings(
                self.settings,
                resolutions=self.conflict_resolutions,
                default_strategy=bulk_strategy,
                import_disabled=effective_import_disabled,
                force_enable=force_enable,
            )
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            RuntimeError,
            SortifyBaseError,
        ) as exc:
            err_msg = f"Failed to save imported rules: {exc}"
            self.announce(err_msg)
            with contextlib.suppress(
                ImportError, RuntimeError, OSError, AttributeError, *_UI_QUERY_ERRORS
            ):
                from app.ui.notifications import notify

                notify(err_msg, type="error")
            with contextlib.suppress(*_UI_QUERY_ERRORS, AttributeError):
                if hasattr(self.app, "notify"):
                    self.app.notify(err_msg, severity="error")
            return

        dis_kw = getattr(self.settings, "DISABLED_KEYWORD_RULES", {}) or {}
        if stage_disabled:
            msg = (
                f"Merged imported rules (new rules staged disabled for review): "
                f"{len(new_kw)} active keyword(s), {len(dis_kw)} disabled keyword(s), "
                f"and {len(new_pol)} policies."
            )
        else:
            msg = (
                f"Merged imported rules: {len(new_kw)} keyword rules and "
                f"{len(new_pol)} policies."
            )
        self.announce(msg)
        with contextlib.suppress(*_UI_QUERY_ERRORS, AttributeError):
            if hasattr(self.app, "notify"):
                self.app.notify(msg)

        with contextlib.suppress(*_UI_QUERY_ERRORS):
            self.dismiss(self.current_result)

    @on(Button.Pressed, "#btn-close-importer")
    def action_close(self) -> None:
        """Close import dialog."""
        self.announce("Closed external rule importer modal.")
        self.dismiss(None)


def _format_policy_type_badge(pol: dict[str, Any]) -> str:
    """Format a compact policy type label including compound/action badges."""
    base_type = str(pol.get("type", "policy"))
    badges: list[str] = []
    if (
        str(pol.get("action", "")).lower() == "unarchive"
        and base_type.lower() != "unarchive"
    ):
        badges.append("unarchive")
    conditions = pol.get("conditions")
    match_mode = pol.get("match_mode")
    if isinstance(conditions, list) and conditions:
        badges.append(str(match_mode or "all").lower())
    elif isinstance(match_mode, str) and match_mode.lower() in {"all", "any", "none"}:
        badges.append(match_mode.lower())
    if pol.get("negate") is True:
        badges.append("not")
    if pol.get("regex") is True:
        badges.append("regex")
    if pol.get("case_sensitive") is True:
        badges.append("case")
    if badges:
        return f"{base_type} [{','.join(badges)}]"
    return base_type


class _PolicyClauseRow(Vertical):
    """Interactive widget row representing one compound PolicyCondition clause."""

    FIELD_OPTIONS: list[tuple[str, str]] = [
        ("Filename (name)", "name"),
        ("Extension", "extension"),
        ("File Content", "content"),
        ("Relative Path", "path"),
        ("Filename or Content", "any_text"),
        ("File Size (size)", "size"),
        ("File Age (age)", "age"),
        ("Modified Date (modified_date)", "modified_date"),
        ("Created Date (created_date)", "created_date"),
        ("EXIF / Photo Date (exif_date)", "exif_date"),
    ]

    TEXT_OPERATOR_OPTIONS: list[tuple[str, str]] = [
        ("contains", "contains"),
        ("equals", "equals"),
        ("starts_with", "starts_with"),
        ("ends_with", "ends_with"),
        ("glob (* / ?)", "glob"),
        ("regex", "regex"),
    ]

    METADATA_OPERATOR_OPTIONS: list[tuple[str, str]] = [
        ("metadata expression", "metadata"),
    ]

    OPERATOR_OPTIONS: list[tuple[str, str]] = [
        *TEXT_OPERATOR_OPTIONS,
        *METADATA_OPERATOR_OPTIONS,
    ]

    METADATA_FIELDS: frozenset[str] = frozenset(
        {"size", "age", "modified_date", "created_date", "exif_date"}
    )

    _FIELD_PLACEHOLDERS: dict[str, str] = {
        "size": "e.g. > 5MB, < 100KB, 1MB..50MB",
        "age": "e.g. > 30d, <= 7d, older than 90d",
        "modified_date": "e.g. < 2025-01-01, in the last 30d, 2024",
        "created_date": "e.g. >= 2025-01-01, older than 1y, 2025-06",
        "exif_date": "e.g. 2024, 2024-01-01..2024-12-31, >= 2025-01-01",
    }
    _DEFAULT_TEXT_PLACEHOLDER = "Clause match value (e.g. pdf, invoice, ^inv_\\d+$)"

    @classmethod
    def _placeholder_for_field(cls, field_val: str) -> str:
        """Return a field-specific placeholder example for the clause value input."""
        return cls._FIELD_PLACEHOLDERS.get(field_val, cls._DEFAULT_TEXT_PLACEHOLDER)

    def __init__(
        self,
        row_index: int,
        clause: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(classes="clause-row", id=f"clause-row-{row_index}")
        self.row_index = row_index
        data = clause or {}
        field_val = str(data.get("field", "name")).strip().lower()
        if field_val not in {opt[1] for opt in self.FIELD_OPTIONS}:
            field_val = "name"
        is_meta = field_val in self.METADATA_FIELDS
        op_val = (
            str(data.get("operator", "metadata" if is_meta else "contains"))
            .strip()
            .lower()
        )
        if is_meta:
            op_val = "metadata"
        elif op_val not in {opt[1] for opt in self.TEXT_OPERATOR_OPTIONS}:
            op_val = "contains"
        self.initial_field = field_val
        self.initial_operator = op_val
        self.initial_value = str(data.get("value", ""))
        self.initial_negate = bool(data.get("negate", False))
        self.initial_case = (
            False if is_meta else bool(data.get("case_sensitive", False))
        )
        self._is_metadata_mode = is_meta
        self._pending_initial_select_values: dict[str, str] = {
            f"sel-clause-field-{row_index}": field_val,
            f"sel-clause-op-{row_index}": op_val,
        }
        self._pending_initial_input_value: str | None = (
            self.initial_value if self.initial_value else None
        )

    def compose(self) -> ComposeResult:
        """Compose clause field, operator, value, and modifier controls."""
        idx = self.row_index
        is_meta = self._is_metadata_mode
        op_options = (
            self.METADATA_OPERATOR_OPTIONS if is_meta else self.TEXT_OPERATOR_OPTIONS
        )
        with Horizontal(classes="clause-selects-row"):
            sel_field = Select(
                self.FIELD_OPTIONS,
                value=self.initial_field,
                allow_blank=False,
                id=f"sel-clause-field-{idx}",
                classes="clause-field-select",
            )
            sel_field.tooltip = (
                "Select document or metadata field to inspect in this clause"
            )
            yield sel_field
            sel_op = Select(
                op_options,
                value=self.initial_operator,
                allow_blank=False,
                disabled=is_meta,
                id=f"sel-clause-op-{idx}",
                classes="clause-op-select",
            )
            sel_op.tooltip = "Select comparison operator for this clause"
            yield sel_op
        inp_val = Input(
            value=self.initial_value,
            placeholder=self._placeholder_for_field(self.initial_field),
            id=f"input-clause-val-{idx}",
            classes="clause-val-input",
        )
        inp_val.tooltip = "Enter value, pattern, or metadata expression to compare against the selected field"
        yield inp_val
        with Horizontal(classes="clause-flags-row"):
            chk_neg = Checkbox(
                "Exclude (NOT)",
                value=self.initial_negate,
                id=f"chk-clause-negate-{idx}",
            )
            chk_neg.tooltip = "Invert this clause (match when condition is NOT met)"
            yield chk_neg
            chk_case = Checkbox(
                "Case-sensitive",
                value=self.initial_case,
                disabled=is_meta,
                id=f"chk-clause-case-{idx}",
            )
            chk_case.tooltip = "Preserve character casing when evaluating this clause"
            yield chk_case
        yield Label(
            "",
            id=f"lbl-clause-badge-{idx}",
            classes="clause-badge hidden",
        )

    def sync_field_controls(self, field_val: str) -> None:
        """Sync operator options, value placeholder, and case-sensitive state for ``field_val``."""
        idx = self.row_index
        norm_field = str(field_val or "name").strip().lower()
        is_meta = norm_field in self.METADATA_FIELDS
        with contextlib.suppress(NoMatches):
            sel_op = self.query_one(f"#sel-clause-op-{idx}", Select)
            inp_val = self.query_one(f"#input-clause-val-{idx}", Input)
            chk_case = self.query_one(f"#chk-clause-case-{idx}", Checkbox)
            inp_val.placeholder = self._placeholder_for_field(norm_field)
            if is_meta:
                if not self._is_metadata_mode:
                    sel_op.set_options(self.METADATA_OPERATOR_OPTIONS)
                sel_op.value = "metadata"
                sel_op.disabled = True
                chk_case.value = False
                chk_case.disabled = True
            else:
                if self._is_metadata_mode:
                    sel_op.set_options(self.TEXT_OPERATOR_OPTIONS)
                    sel_op.value = "contains"
                sel_op.disabled = False
                chk_case.disabled = False
            self._is_metadata_mode = is_meta

    def set_trace_badge(self, trace: Any | None) -> None:
        """Update the live pass/fail badge and observed value for this clause row."""
        from rich.text import Text

        with contextlib.suppress(NoMatches):
            badge = self.query_one(f"#lbl-clause-badge-{self.row_index}", Label)
            if trace is None:
                badge.update("")
                badge.add_class("hidden")
                badge.remove_class("clause-pass")
                badge.remove_class("clause-fail")
                return
            obs = str(getattr(trace, "observed", "") or "")
            if len(obs) > 48:
                obs = f"{obs[:45]}..."
            prefix = "✓ PASS" if getattr(trace, "matched", False) else "✗ FAIL"
            err = getattr(trace, "error", None)
            text_str = (
                f"{prefix} | {err}"
                if err
                else (f"{prefix} | observed: {obs}" if obs else prefix)
            )
            badge.update(Text(text_str))
            badge.remove_class("hidden")
            if getattr(trace, "matched", False):
                badge.add_class("clause-pass")
                badge.remove_class("clause-fail")
            else:
                badge.add_class("clause-fail")
                badge.remove_class("clause-pass")

    def to_condition_dict(self) -> dict[str, Any]:
        """Extract normalized PolicyCondition dictionary from widget state."""
        idx = self.row_index
        try:
            field_sel = self.query_one(f"#sel-clause-field-{idx}", Select)
            op_sel = self.query_one(f"#sel-clause-op-{idx}", Select)
            val_inp = self.query_one(f"#input-clause-val-{idx}", Input)
            neg_chk = self.query_one(f"#chk-clause-negate-{idx}", Checkbox)
            case_chk = self.query_one(f"#chk-clause-case-{idx}", Checkbox)
        except NoMatches:
            cond: dict[str, Any] = {
                "field": self.initial_field,
                "operator": self.initial_operator,
                "value": self.initial_value.strip(),
            }
            if self.initial_negate:
                cond["negate"] = True
            if self.initial_case:
                cond["case_sensitive"] = True
            return cond

        field_str = (
            self.initial_field
            if _is_select_blank(field_sel.value)
            else str(field_sel.value)
        )
        is_meta = field_str in self.METADATA_FIELDS
        op_str = (
            "metadata"
            if is_meta
            else (
                self.initial_operator
                if _is_select_blank(op_sel.value)
                else str(op_sel.value)
            )
        )
        cond = {
            "field": field_str,
            "operator": op_str,
            "value": val_inp.value.strip(),
        }
        if neg_chk.value:
            cond["negate"] = True
        if not is_meta and case_chk.value:
            cond["case_sensitive"] = True
        return cond


class RuleEditModal(_UnsavedChangesGuardMixin, ResponsiveModalScreen[dict | None]):
    """Modal screen for adding or editing keyword rules and compound boolean policies with live sample preview."""

    BINDINGS = [
        Binding("ctrl+s", "save", "Save rule", show=True),
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MATCH_MODE_OPTIONS: list[tuple[str, str]] = [
        ("Simple Keyword / Pattern", "simple"),
        ("All conditions (AND)", "all"),
        ("Any condition (OR)", "any"),
        ("None of conditions (NOR)", "none"),
    ]

    MODAL_CSS = """
    .rule-edit-box {
        width: 86%;
        max-width: 76;
        max-height: 92%;
    }
    .hidden {
        display: none;
    }
    .field-label {
        margin-top: 1;
        color: $text;
        text-style: bold;
    }
    .rule-flags-row, .clause-flags-row {
        height: auto;
        width: 100%;
        margin-top: 0;
    }
    .rule-flags-row Checkbox, .clause-flags-row Checkbox {
        width: auto;
        margin-right: 1;
    }
    #compound-clauses-section {
        height: auto;
        width: 100%;
        margin-top: 1;
    }
    #compound-clauses-section.hidden {
        display: none;
    }
    #compound-clauses-list {
        height: auto;
        width: 100%;
    }
    .clause-row {
        height: auto;
        width: 100%;
        border: solid $primary;
        padding: 0 1;
        margin-bottom: 1;
    }
    .clause-selects-row {
        height: auto;
        width: 100%;
    }
    .clause-field-select, .clause-op-select {
        width: 1fr;
    }
    .clause-badge {
        width: 100%;
        height: auto;
        margin-top: 0;
    }
    .clause-badge.hidden {
        display: none;
    }
    .clause-badge.clause-pass {
        color: $success;
        text-style: bold;
    }
    .clause-badge.clause-fail {
        color: $error;
        text-style: bold;
    }
    .clause-button-row {
        layout: grid;
        grid-size: 2;
        grid-columns: 1fr 1fr;
        grid-gutter: 0 1;
        height: auto;
        width: 100%;
        margin-top: 0;
    }
    .clause-button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    .nested-groups-note {
        color: $accent;
        margin-bottom: 1;
    }
    .policy-grid {
        height: auto;
        width: 100%;
    }
    .preview-box {
        margin-top: 1;
        padding: 0 1;
        border: solid $accent;
        height: auto;
    }
    .preview-status {
        color: $text;
        margin-top: 0;
    }
    .preview-status.loading {
        color: $accent;
    }
    .preview-status.match {
        color: $success;
        text-style: bold;
    }
    .preview-status.no-match {
        color: $warning;
        text-style: bold;
    }
    .preview-details {
        color: $text-muted;
        height: auto;
        margin-top: 0;
    }
    .preview-details.hidden {
        display: none;
    }
    .preview-details.shadow-warning {
        color: $warning;
        text-style: bold;
    }
    .error-label {
        color: $error;
        text-style: bold;
        margin-top: 1;
        display: none;
    }
    .error-label.visible {
        display: block;
    }
    .button-row {
        layout: grid;
        grid-size: 2;
        grid-columns: 1fr 1fr;
        grid-gutter: 0 1;
    }
    .button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus, Input:focus, Select:focus, Checkbox:focus {
        border: heavy $accent;
        text-style: bold;
    }
    RuleEditModal {
        &.compact .rule-edit-box, &.narrow .rule-edit-box {
            width: 96%;
            max-height: 96%;
        }
        &.compact .modal-title {
            margin-bottom: 0;
        }
        &.compact .field-label {
            margin-top: 0;
        }
        &.compact #compound-clauses-section {
            margin-top: 0;
        }
        &.compact .clause-row {
            margin-bottom: 0;
        }
        &.compact .clause-button-row Button {
            height: 1;
            min-height: 1;
            border: none;
            padding: 0;
            margin: 0;
        }
        &.compact .preview-box {
            margin-top: 0;
        }
        &.compact .button-row {
            margin-top: 0;
        }
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
            padding: 0;
            margin: 0;
        }
    }
    """

    RULE_TYPE_OPTIONS: list[tuple[str, str]] = [
        ("Keyword (substring)", "keyword"),
        ("Pattern (regex / glob)", "pattern"),
        ("Override", "override"),
        ("Action", "action"),
        ("File Age (e.g. > 30d)", "age"),
        ("Modified Date (e.g. < 2025-01-01)", "modified_date"),
        ("Created Date (e.g. > 2024-01-01)", "created_date"),
        ("EXIF / PDF Date (e.g. < 2023-06-01)", "exif_date"),
        ("File Size (e.g. > 10MB)", "size"),
        ("Compliance", "compliance"),
        ("Unarchive", "unarchive"),
        ("Duplicate", "duplicate"),
    ]
    MAX_WORKSPACE_PREVIEW_FILES: int = 200
    PREVIEW_DEBOUNCE_SECONDS: float = 0.15

    def __init__(
        self,
        title: str = "Add Keyword Rule",
        pattern: str = "",
        target_folder: str = "",
        policy: dict[str, Any] | None = None,
        rule_kind: str = "keyword",
        policy_type: str = "keyword",
        priority: int = 0,
        halting: bool = False,
        action: str = "",
        enabled: bool = True,
        settings: Any = None,
        base_dir: str | None = None,
        source_dirs: list[str] | None = None,
        db: Any = None,
        *,
        rename_pattern: str = "",
        rule_type: str | None = None,
        rule_action: str | None = None,
    ):
        super().__init__()
        self.title_text = title
        self.initial_policy = (
            copy.deepcopy(policy) if isinstance(policy, dict) else None
        )
        self.initial_pattern = (
            pattern
            if pattern
            else (
                str(self.initial_policy.get("expression", ""))
                if self.initial_policy
                else ""
            )
        )
        self.initial_target = (
            target_folder
            if target_folder
            else (
                str(self.initial_policy.get("target_path", ""))
                if self.initial_policy
                else ""
            )
        )

        norm_kind = str(rule_kind or "").strip().lower()
        if rule_type is not None:
            legacy_rt = str(rule_type).strip().lower()
            if norm_kind in ("", "keyword") and legacy_rt and legacy_rt != "keyword":
                norm_kind = "policy"
            if policy_type == "keyword" and legacy_rt:
                policy_type = legacy_rt
        eff_action = (
            action
            or rule_action
            or (self.initial_policy.get("action") if self.initial_policy else "")
            or ""
        )
        if norm_kind in ("", "keyword") and (
            self.initial_policy is not None or bool(str(eff_action).strip())
        ):
            norm_kind = "policy"
        self.initial_kind = (
            norm_kind
            if norm_kind in ("keyword", "policy", "learned", "extension")
            else "keyword"
        )

        raw_pol_type = (
            policy_type
            if policy_type != "keyword" or self.initial_policy is None
            else str(self.initial_policy.get("type", "keyword"))
        )
        self.initial_policy_type = str(raw_pol_type or "keyword").strip().lower()
        self.initial_priority = (
            int(priority)
            if (priority or self.initial_policy is None)
            else int(self.initial_policy.get("priority", 0) or 0)
        )
        self.initial_halting = bool(
            halting
            or (
                self.initial_policy.get("halting", False)
                if self.initial_policy
                else False
            )
        )
        self.initial_action = str(eff_action).strip()
        eff_rename = (
            rename_pattern
            or (
                self.initial_policy.get("rename_pattern") if self.initial_policy else ""
            )
            or ""
        )
        self.initial_rename_pattern = str(eff_rename).strip()
        self.initial_enabled = bool(
            self.initial_policy.get("enabled", enabled)
            if self.initial_policy is not None
            else enabled
        )
        self.settings = settings
        self.base_dir = base_dir
        self.source_dirs = source_dirs
        self.db = db
        self._baseline_draft: dict[str, Any] | None = None
        self._workspace_items: list[tuple[str, str, str]] = []
        self._total_discovered_files: int = 0
        self._sample_options_seeded: bool = False
        self._workspace_discovery_done: bool = False
        self._text_cache: dict[str, str] = {}
        self._mounted_ready: bool = False
        self._preview_generation: int = 0
        self._preview_debounce_timer: Timer | None = None
        self._preview_worker: Worker[Any] | None = None
        self._suppress_preview_announce: bool = False

        raw_conditions = (
            self.initial_policy.get("conditions")
            if isinstance(self.initial_policy, dict)
            else None
        )
        raw_mode = (
            str(self.initial_policy.get("match_mode", "")).lower()
            if isinstance(self.initial_policy, dict)
            else ""
        )
        if isinstance(raw_conditions, list) and raw_conditions:
            self.initial_match_mode = (
                raw_mode if raw_mode in {"all", "any", "none"} else "all"
            )
        elif raw_mode in {"all", "any", "none"}:
            self.initial_match_mode = raw_mode
        else:
            self.initial_match_mode = "simple"

        self.initial_negate = bool(
            self.initial_policy.get("negate", False) if self.initial_policy else False
        )
        self.initial_regex = bool(
            self.initial_policy.get("regex", False) if self.initial_policy else False
        )
        self.initial_case_sensitive = bool(
            self.initial_policy.get("case_sensitive", False)
            if self.initial_policy
            else False
        )

        self._initial_leaf_clauses: list[dict[str, Any]] = []
        self._nested_groups: list[dict[str, Any]] = []
        if isinstance(raw_conditions, list):
            for item in raw_conditions:
                if isinstance(item, dict):
                    if "conditions" in item:
                        self._nested_groups.append(copy.deepcopy(item))
                    else:
                        self._initial_leaf_clauses.append(copy.deepcopy(item))

        self._next_clause_idx = 0
        self._initial_auto_summary = ""
        if self.initial_policy and isinstance(raw_conditions, list) and raw_conditions:
            from app.core.policy_engine import summarize_policy_conditions

            self._initial_auto_summary = summarize_policy_conditions(
                raw_conditions,
                match_mode=self.initial_match_mode,
                negate=self.initial_negate,
            )

    def compose(self) -> ComposeResult:
        """Compose rule editor inputs, compound clause builder, policy attributes, live sample preview, and action buttons."""
        kind_options: list[tuple[str, str]] = [
            ("Keyword Rule", "keyword"),
            ("Policy Rule", "policy"),
        ]
        if self.initial_kind == "learned":
            kind_options.insert(0, ("Learned Rule", "learned"))
        elif self.initial_kind == "extension":
            kind_options.insert(0, ("Extension Rule", "extension"))

        policy_types: list[tuple[str, str]] = list(self.RULE_TYPE_OPTIONS)
        known_pol_vals = {val for _lbl, val in policy_types}
        if self.initial_policy_type and self.initial_policy_type not in known_pol_vals:
            policy_types.append(
                (self.initial_policy_type.title(), self.initial_policy_type)
            )

        pol_cls = (
            "policy-grid" if self.initial_kind == "policy" else "policy-grid hidden"
        )
        compound_classes = "" if self.initial_match_mode != "simple" else "hidden"

        with ModalBox(classes="rule-edit-box modal-box"):
            yield Heading(
                self.title_text, level=1, classes="modal-title", id="modal-title"
            )
            with Vertical(classes="modal-body"):
                yield Label("Rule Category:", classes="field-label")
                sel_kind = Select(
                    kind_options,
                    value=self.initial_kind,
                    allow_blank=False,
                    id="select-rule-kind",
                )
                sel_kind.tooltip = (
                    "Select whether to save a keyword rule or a prioritized policy"
                )
                yield sel_kind

                yield Label("Match Mode:", classes="field-label")
                sel_mode = Select(
                    self.MATCH_MODE_OPTIONS,
                    value=self.initial_match_mode,
                    allow_blank=False,
                    id="sel-rule-match-mode",
                )
                sel_mode.tooltip = "Choose simple single-pattern mode or compound boolean condition mode"
                yield sel_mode

                with Horizontal(classes="rule-flags-row"):
                    chk_negate = Checkbox(
                        "Negate",
                        value=self.initial_negate,
                        id="chk-rule-negate",
                    )
                    chk_negate.tooltip = "Negate the overall rule match result"
                    yield chk_negate
                    chk_regex = Checkbox(
                        "Regex",
                        value=self.initial_regex,
                        id="chk-rule-regex",
                    )
                    chk_regex.tooltip = (
                        "Evaluate expression as a bounded ReDoS-safe regular expression"
                    )
                    yield chk_regex
                    chk_case = Checkbox(
                        "Case-sensitive",
                        value=self.initial_case_sensitive,
                        id="chk-rule-case",
                    )
                    chk_case.tooltip = "Match character casing exactly"
                    yield chk_case

                yield Label(
                    "Pattern / Expression:",
                    classes="field-label",
                    id="lbl-rule-pattern",
                )
                inp_pattern = Input(
                    value=self.initial_pattern,
                    placeholder="e.g. invoice, ^INV-\\d+, > 30d, > 10MB (auto-summarized in compound mode)",
                    id="input-rule-pattern",
                )
                inp_pattern.tooltip = "Keyword substring or policy expression (regex, glob, age, date, or size)"
                yield inp_pattern

                with Vertical(
                    id="compound-clauses-section",
                    classes=compound_classes,
                ):
                    yield Label("Condition Clauses:", classes="field-label")
                    if self._nested_groups:
                        yield Label(
                            f"Preserving {len(self._nested_groups)} nested condition group(s) from imported policy.",
                            classes="nested-groups-note",
                            id="lbl-nested-groups-note",
                        )
                    with Vertical(id="compound-clauses-list"):
                        initial_clauses: list[dict[str, Any] | None] = list(
                            self._initial_leaf_clauses
                        )
                        if (
                            self.initial_match_mode != "simple"
                            and not initial_clauses
                            and not self._nested_groups
                        ):
                            initial_clauses = [None]
                        for clause in initial_clauses:
                            row = _PolicyClauseRow(self._next_clause_idx, clause=clause)
                            self._next_clause_idx += 1
                            yield row
                    with Horizontal(classes="clause-button-row"):
                        btn_add_clause = Button(
                            "Add Clause", id="btn-add-clause", variant="default"
                        )
                        btn_add_clause.tooltip = "Append another condition clause"
                        yield btn_add_clause
                        btn_rem_clause = Button(
                            "Remove Clause", id="btn-remove-clause", variant="default"
                        )
                        btn_rem_clause.tooltip = "Remove the last condition clause"
                        yield btn_rem_clause

                yield Label("Target Folder:", classes="field-label")
                inp_target = Input(
                    value=self.initial_target,
                    placeholder="e.g. Finances/Invoices (optional for trash / duplicate policies)",
                    id="input-rule-target",
                )
                inp_target.tooltip = "Relative destination folder inside the active workspace (leave blank for trash or duplicate policies)"
                yield inp_target

                yield Label("Rename Template (optional):", classes="field-label")
                inp_rename = Input(
                    value=self.initial_rename_pattern,
                    placeholder="e.g. {date}_{stem}{extension}",
                    id="input-rule-rename-pattern",
                )
                inp_rename.tooltip = (
                    "Optional filename rename template (e.g. {date}_{stem}{extension})"
                )
                yield inp_rename

                with Vertical(id="policy-fields-container", classes=pol_cls):
                    yield Label("Policy Type:", classes="field-label")
                    sel_ptype = Select(
                        policy_types,
                        value=self.initial_policy_type,
                        allow_blank=False,
                        id="select-policy-type",
                    )
                    sel_ptype.tooltip = "Select policy evaluation strategy"
                    yield sel_ptype

                    yield Label("Priority (integer):", classes="field-label")
                    inp_prio = Input(
                        value=str(self.initial_priority),
                        placeholder="e.g. 10 (higher runs first)",
                        id="input-policy-priority",
                    )
                    inp_prio.tooltip = (
                        "Integer priority; higher-priority policies evaluate first"
                    )
                    yield inp_prio

                    yield Label("Policy Action (optional):", classes="field-label")
                    inp_action = Input(
                        value=self.initial_action,
                        placeholder="archive, retain, quarantine, redact, unarchive, trash",
                        id="input-policy-action",
                    )
                    inp_action.tooltip = "Optional policy action (archive, retain, quarantine, redact, unarchive, trash)"
                    yield inp_action

                    chk_halt = Checkbox(
                        "Halting (stop evaluating lower-priority rules on non-match)",
                        value=self.initial_halting,
                        id="chk-policy-halting",
                    )
                    chk_halt.tooltip = "Stop evaluating lower-priority rules when this rule does not match"
                    yield chk_halt

                with Vertical(id="rule-preview-box", classes="preview-box"):
                    yield Label("Sample File Preview:", classes="field-label")
                    sel_sample = Select(
                        [],
                        allow_blank=True,
                        prompt="Select workspace sample file...",
                        id="select-sample-file",
                        disabled=True,
                    )
                    sel_sample.tooltip = "Choose a workspace file to live-test this rule without moving files"
                    yield sel_sample
                    yield Label(
                        "Scanning workspace files for sample preview...",
                        classes="preview-status loading",
                        id="lbl-rule-preview",
                    )
                    yield Static(
                        "",
                        classes="preview-details hidden",
                        id="lbl-rule-preview-details",
                    )
                yield Label("", classes="error-label", id="lbl-rule-error")
            with Horizontal(classes="button-row"):
                btn_cancel = Button(
                    "Cancel", id="btn-cancel-edit-rule", variant="default"
                )
                btn_cancel.tooltip = "Cancel and discard rule changes"
                yield btn_cancel
                btn_save = Button("Save Rule", id="btn-save-rule", variant="primary")
                btn_save.tooltip = "Validate rule conditions and target path, then save"
                yield btn_save

    def _discover_workspace_files_with_total(
        self,
        *,
        settings: Any = None,
        base_dir: str | None = None,
        source_dirs: list[str] | None = None,
    ) -> tuple[list[tuple[str, str, str]], int]:
        """Discover candidate workspace files and return ``(capped_items, total_discovered_count)``."""
        import os

        from app.core.scanner import (
            get_files_from_sources,
            get_files_recursively,
            parse_item_identifier,
        )

        eff_settings = settings if settings is not None else self.settings
        eff_base = base_dir if base_dir is not None else self.base_dir
        eff_sources = source_dirs if source_dirs is not None else self.source_dirs
        if eff_settings is None or eff_base is None or eff_sources is None:
            active_app: Any = None
            with contextlib.suppress(ScreenStackError, AttributeError):
                active_app = self.app
            if eff_settings is None:
                eff_settings = getattr(active_app, "settings", None)
            if eff_base is None:
                eff_base = getattr(active_app, "base_dir", None)
            if eff_sources is None:
                eff_sources = getattr(active_app, "source_dirs", None)

        raw_items: list[str] = []
        if eff_sources and isinstance(eff_sources, list) and len(eff_sources) > 0:
            valid_sources = [s for s in eff_sources if s and os.path.isdir(str(s))]
            if valid_sources:
                raw_items = get_files_from_sources(valid_sources, settings=eff_settings)
        if not raw_items and eff_base and os.path.isdir(str(eff_base)):
            raw_items = get_files_recursively(str(eff_base), settings=eff_settings)

        total_discovered = len(raw_items)
        discovered: list[tuple[str, str, str]] = []
        for item in raw_items[: self.MAX_WORKSPACE_PREVIEW_FILES]:
            s_root, rel_p = parse_item_identifier(
                item, default_base_dir=str(eff_base or "")
            )
            discovered.append((item, s_root, rel_p))
        return discovered, total_discovered

    def _discover_workspace_files(
        self,
        *,
        settings: Any = None,
        base_dir: str | None = None,
        source_dirs: list[str] | None = None,
    ) -> list[tuple[str, str, str]]:
        """Discover candidate workspace files as (item_id, src_root, rel_path) tuples."""
        discovered, total_discovered = self._discover_workspace_files_with_total(
            settings=settings,
            base_dir=base_dir,
            source_dirs=source_dirs,
        )
        self._total_discovered_files = total_discovered
        return discovered

    def _get_item_text(
        self,
        src_root: str,
        rel_path: str,
        *,
        text_cache: dict[str, str] | None = None,
        new_cache_entries: dict[str, str] | None = None,
        eff_settings: Any = None,
        eff_db: Any = None,
        eff_base: str | None = None,
    ) -> str:
        """Load cached or local offline text for a workspace item."""
        import os

        from app.core.extractor import _read_preview_text_offline

        abs_p = (
            os.path.abspath(os.path.join(src_root, rel_path))
            if src_root
            else os.path.abspath(rel_path)
        )
        if new_cache_entries is not None and abs_p in new_cache_entries:
            return new_cache_entries[abs_p]
        cache_lookup = self._text_cache if text_cache is None else text_cache
        if abs_p in cache_lookup:
            return cache_lookup[abs_p]

        resolved_settings = eff_settings if eff_settings is not None else self.settings
        resolved_db = eff_db if eff_db is not None else self.db
        resolved_base = eff_base if eff_base is not None else self.base_dir
        if resolved_settings is None or resolved_db is None or resolved_base is None:
            active_app: Any = None
            with contextlib.suppress(ScreenStackError, AttributeError):
                active_app = self.app
            if resolved_settings is None:
                resolved_settings = getattr(active_app, "settings", None)
            if resolved_db is None:
                resolved_db = getattr(active_app, "db", None)
            if resolved_base is None:
                resolved_base = getattr(active_app, "base_dir", None)

        raw_text, _src = _read_preview_text_offline(
            abs_p,
            settings=resolved_settings,
            db=resolved_db,
            base_dir=src_root or resolved_base,
            fast_preview=True,
        )
        resolved_text = raw_text or ""
        if new_cache_entries is not None:
            new_cache_entries[abs_p] = resolved_text
        elif text_cache is None:
            self._text_cache[abs_p] = resolved_text
        return resolved_text

    def _read_draft_state(self) -> dict[str, Any]:
        """Collect current draft input values from form widgets."""
        kind_val = self.initial_kind
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            sel_k = self.query_one("#select-rule-kind", Select).value
            if not _is_select_blank(sel_k):
                kind_val = str(sel_k)

        match_mode = self.initial_match_mode
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            sel_m = self.query_one("#sel-rule-match-mode", Select).value
            if not _is_select_blank(sel_m):
                match_mode = str(sel_m)

        negate_val = self.initial_negate
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            negate_val = bool(self.query_one("#chk-rule-negate", Checkbox).value)

        regex_val = self.initial_regex
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            regex_val = bool(self.query_one("#chk-rule-regex", Checkbox).value)

        case_val = self.initial_case_sensitive
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            case_val = bool(self.query_one("#chk-rule-case", Checkbox).value)

        pattern_val = self.query_one("#input-rule-pattern", Input).value.strip()
        target_val = self.query_one("#input-rule-target", Input).value.strip()

        rename_val = self.initial_rename_pattern
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            rename_val = self.query_one(
                "#input-rule-rename-pattern", Input
            ).value.strip()

        pol_type = self.initial_policy_type
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            sel_pt = self.query_one("#select-policy-type", Select).value
            if not _is_select_blank(sel_pt):
                pol_type = str(sel_pt)

        prio_raw = str(self.initial_priority)
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            prio_raw = self.query_one("#input-policy-priority", Input).value.strip()

        action_val = self.initial_action
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            action_val = self.query_one("#input-policy-action", Input).value.strip()

        halting_val = self.initial_halting
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            halting_val = bool(self.query_one("#chk-policy-halting", Checkbox).value)

        raw_conditions: list[dict[str, Any]] = []
        clause_row_indices: list[int] = []
        if match_mode != "simple":
            try:
                clauses_list = self.query_one("#compound-clauses-list", Vertical)
                rows = list(clauses_list.query(_PolicyClauseRow))
                for r in rows:
                    c_dict = r.to_condition_dict()
                    if c_dict.get("value"):
                        raw_conditions.append(c_dict)
                        clause_row_indices.append(r.row_index)
                raw_conditions.extend(copy.deepcopy(self._nested_groups))
            except _UI_QUERY_ERRORS:
                raw_conditions = copy.deepcopy(self._nested_groups)

        return {
            "kind": kind_val,
            "match_mode": match_mode,
            "negate": negate_val,
            "regex": regex_val,
            "case_sensitive": case_val,
            "conditions": raw_conditions,
            "clause_row_indices": clause_row_indices,
            "pattern": pattern_val,
            "target": target_val,
            "rename_pattern": rename_val,
            "policy_type": pol_type,
            "priority_raw": prio_raw,
            "action": action_val,
            "halting": halting_val,
        }

    def _normalized_draft_snapshot(self) -> dict[str, Any]:
        """Return a normalized draft snapshot excluding transient clause row indices."""
        snapshot = copy.deepcopy(self._read_draft_state())
        snapshot.pop("clause_row_indices", None)
        return snapshot

    def _has_unsaved_changes(self) -> bool:
        """Return True when the current rule draft differs from the mounted baseline."""
        if self._baseline_draft is None:
            return False
        try:
            current = self._normalized_draft_snapshot()
        except (NoMatches, LookupError, AttributeError):
            return False
        return current != self._baseline_draft

    @staticmethod
    def _parse_extension_patterns(raw: str) -> list[str]:
        """Parse comma-separated extension entries, trimming whitespace and deduplicating."""
        items: list[str] = []
        for part in str(raw or "").split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
        return items

    def _matches_draft(
        self,
        draft: dict[str, Any],
        src_root: str,
        rel_path: str,
        *,
        text_cache: dict[str, str] | None = None,
        new_cache_entries: dict[str, str] | None = None,
        eff_settings: Any = None,
        eff_db: Any = None,
        eff_base: str | None = None,
    ) -> bool:
        """Evaluate whether a workspace file matches the current draft rule locally."""
        import os
        import re

        from app.core.network_guard import block_external_network
        from app.core.policy_engine import METADATA_POLICY_TYPES, PolicyEngine

        pattern = draft["pattern"]
        kind = draft["kind"]
        pol_type = draft["policy_type"]
        match_mode = draft["match_mode"]
        is_compound = match_mode != "simple"
        has_flags = bool(draft["negate"] or draft["regex"] or draft["case_sensitive"])
        conditions = draft["conditions"]

        eff_pattern = pattern
        if (
            not is_compound
            and not eff_pattern
            and kind == "policy"
            and pol_type == "duplicate"
        ):
            eff_pattern = "*"

        if is_compound:
            if not conditions:
                return False
        elif not eff_pattern and not (
            kind == "policy" and pol_type in ("unarchive", "duplicate")
        ):
            return False

        with block_external_network("inline rule preview"):
            abs_p = (
                os.path.abspath(os.path.join(src_root, rel_path))
                if src_root
                else os.path.abspath(rel_path)
            )
            wants_policy = bool(
                kind == "policy"
                or is_compound
                or has_flags
                or (
                    kind in ("keyword", "learned", "extension")
                    and (draft["rename_pattern"] or draft["action"])
                )
            )
            if (
                (
                    not is_compound
                    and kind == "policy"
                    and pol_type in METADATA_POLICY_TYPES
                )
                or (
                    is_compound
                    and not PolicyEngine._conditions_inspect_content(conditions)
                )
                or (not wants_policy and kind == "extension")
            ):
                doc_text = ""
                status_tag: str | None = None
            else:
                doc_text = self._get_item_text(
                    src_root,
                    rel_path,
                    text_cache=text_cache,
                    new_cache_entries=new_cache_entries,
                    eff_settings=eff_settings,
                    eff_db=eff_db,
                    eff_base=eff_base,
                )
                status_re = (
                    re.match(r"^\[STATUS:(.*?)\]$", doc_text.strip())
                    if doc_text
                    else None
                )
                status_tag = status_re.group(1) if status_re else None

            if wants_policy:
                try:
                    prio_int = int(draft["priority_raw"] or "0")
                except ValueError:
                    prio_int = 0
                eff_type = pol_type if kind == "policy" else "keyword"
                pol_dict: dict[str, Any] = {
                    "type": eff_type,
                    "expression": eff_pattern or "*",
                    "target_path": draft["target"],
                    "priority": prio_int,
                    "halting": draft["halting"],
                    "enabled": True,
                }
                if is_compound:
                    pol_dict["match_mode"] = match_mode
                    pol_dict["conditions"] = conditions
                if draft["negate"]:
                    pol_dict["negate"] = True
                if draft["regex"]:
                    pol_dict["regex"] = True
                if draft["case_sensitive"]:
                    pol_dict["case_sensitive"] = True
                if draft["action"]:
                    pol_dict["action"] = draft["action"]
                try:
                    return bool(
                        PolicyEngine.match_policy(
                            pol_dict,
                            rel_path,
                            doc_text,
                            status_tag,
                            abs_file_path=abs_p,
                        )
                    )
                except (
                    ValueError,
                    TypeError,
                    KeyError,
                    re.error,
                    OSError,
                    RuntimeError,
                ):
                    return False

            filename_only = os.path.basename(rel_path).lower()
            doc_lower = (doc_text or "").lower()
            text_to_search = (
                filename_only if status_tag else f"{filename_only} {doc_lower}"
            )
            if kind == "learned":
                from app.core.metadata import matches_learned_rule_pattern

                return matches_learned_rule_pattern(pattern, filename_only)
            if kind == "extension":
                from app.core.metadata import (
                    _iter_candidate_extensions,
                    _match_extension_in_collection,
                )

                exts = self._parse_extension_patterns(pattern)
                if not exts:
                    return False
                candidate_exts = _iter_candidate_extensions(filename_only)
                return any(
                    _match_extension_in_collection(cand_ext, cand_ext.lstrip("."), exts)
                    for cand_ext in candidate_exts
                )
            return pattern.lower() in text_to_search

    def _cancel_pending_preview(self) -> int:
        """Stop any pending preview debounce timer, cancel in-flight worker, and advance generation."""
        timer = self._preview_debounce_timer
        if timer is not None:
            timer.stop()
            self._preview_debounce_timer = None
        self._preview_generation += 1
        worker = self._preview_worker
        if worker is not None and not worker.is_finished:
            worker.cancel()
        return self._preview_generation

    def _set_preview_label(
        self,
        lbl: Label,
        msg: str,
        *,
        state: str = "neutral",
        announce_change: bool = False,
    ) -> None:
        """Update `#lbl-rule-preview` text and state class cleanly."""
        lbl.update(msg)
        lbl.remove_class("loading")
        lbl.remove_class("match")
        lbl.remove_class("no-match")
        if state in ("loading", "match", "no-match"):
            lbl.add_class(state)
        if announce_change:
            self.announce(msg)

    def _validate_draft_syntax(self, draft: dict[str, Any]) -> str | None:
        """Validate regex and metadata expressions synchronously; return error message or None."""
        from app.core.policy_engine import (
            METADATA_POLICY_TYPES,
            validate_metadata_expression,
            validate_policy_conditions,
            validate_safe_regex,
        )

        pattern = draft["pattern"]
        kind = draft["kind"]
        pol_type = draft["policy_type"]
        is_compound = draft["match_mode"] != "simple"

        if is_compound:
            conditions = draft.get("conditions")
            if conditions:
                try:
                    validate_policy_conditions(conditions)
                except ValueError as exc:
                    return str(exc)
            return None

        if not is_compound and draft["regex"] and pattern:
            try:
                validate_safe_regex(pattern, case_sensitive=draft["case_sensitive"])
            except ValueError as exc:
                return f"Invalid regex expression: {exc}"
        elif (
            not is_compound
            and kind == "policy"
            and pol_type == "pattern"
            and pattern
            and not pattern.startswith(("*", "?"))
        ):
            import re

            try:
                re.compile(pattern)
            except re.error as exc:
                return f"Invalid regex expression: {exc}"
        elif (
            not is_compound
            and kind == "policy"
            and pol_type in METADATA_POLICY_TYPES
            and pattern
        ):
            try:
                validate_metadata_expression(pol_type, pattern)
            except ValueError as exc:
                return f"Invalid {pol_type} expression: {exc}"
        return None

    def _launch_preview_worker(
        self,
        *,
        generation: int,
        draft: dict[str, Any],
        selected_item: str | None,
        announce_change: bool,
    ) -> None:
        """Capture UI-thread state and start the background preview evaluation worker."""
        if not self.is_attached or generation != self._preview_generation:
            return
        active_app: Any = None
        with contextlib.suppress(ScreenStackError, AttributeError):
            active_app = self.app
        eff_settings = self.settings or getattr(active_app, "settings", None)
        eff_db = self.db if self.db is not None else getattr(active_app, "db", None)
        eff_base = self.base_dir or getattr(active_app, "base_dir", None)
        workspace_items = list(self._workspace_items)
        text_cache_snapshot = dict(self._text_cache)
        self._preview_worker = self._evaluate_preview_worker(
            generation,
            draft,
            selected_item,
            workspace_items,
            text_cache_snapshot,
            eff_settings,
            eff_db,
            eff_base,
            announce_change,
        )

    def _clear_clause_badges(self) -> None:
        """Hide live pass/fail trace badges on all mounted ``_PolicyClauseRow`` widgets."""
        with contextlib.suppress(NoMatches):
            clauses_list = self.query_one("#compound-clauses-list", Vertical)
            for row in clauses_list.query(_PolicyClauseRow):
                row.set_trace_badge(None)

    def _set_preview_details(
        self,
        lines: list[str],
        *,
        is_warning: bool = False,
    ) -> None:
        """Update `#lbl-rule-preview-details` with shadowing, sample, and truncation lines."""
        from rich.text import Text

        with contextlib.suppress(NoMatches):
            details = self.query_one("#lbl-rule-preview-details", Static)
            if not lines:
                details.update("")
                details.add_class("hidden")
                details.remove_class("shadow-warning")
                return
            details.update(Text("\n".join(lines)))
            details.remove_class("hidden")
            details.set_class(is_warning, "shadow-warning")

    def _build_draft_policy_dict(self, draft: dict[str, Any]) -> dict[str, Any]:
        """Build an in-memory policy dictionary representing the current draft."""
        kind = draft["kind"]
        pol_type = draft["policy_type"]
        match_mode = draft["match_mode"]
        is_compound = match_mode != "simple"
        pattern = draft["pattern"]
        eff_pattern = pattern
        if (
            not is_compound
            and not eff_pattern
            and kind == "policy"
            and pol_type == "duplicate"
        ):
            eff_pattern = "*"
        try:
            prio_int = int(draft["priority_raw"] or "0")
        except ValueError:
            prio_int = 0
        eff_type = pol_type if kind == "policy" else "keyword"
        pol_dict: dict[str, Any] = {
            "type": eff_type,
            "expression": eff_pattern or "*",
            "target_path": draft["target"] or "__draft_target__",
            "priority": prio_int,
            "halting": draft["halting"],
            "enabled": True,
            "_is_draft": True,
        }
        if is_compound:
            pol_dict["match_mode"] = match_mode
            pol_dict["conditions"] = draft["conditions"]
        if draft["negate"]:
            pol_dict["negate"] = True
        if draft["regex"]:
            pol_dict["regex"] = True
        if draft["case_sensitive"]:
            pol_dict["case_sensitive"] = True
        if draft["action"]:
            pol_dict["action"] = draft["action"]
        return pol_dict

    def _build_draft_preview_settings(
        self, draft: dict[str, Any], eff_settings: Any
    ) -> tuple[Any, str, str]:
        """Clone active settings with the draft rule inserted for precedence shadowing checks.

        Returns ``(preview_settings, draft_kind, draft_sentinel_key)``.
        """
        from types import SimpleNamespace

        policies: list[dict[str, Any]] = []
        raw_pols = getattr(eff_settings, "POLICIES", None) or []
        skipped_initial_pol = False
        for p in raw_pols:
            p_dict = dict(p) if isinstance(p, dict) else p.model_dump()
            if (
                not skipped_initial_pol
                and self.initial_policy is not None
                and p_dict == self.initial_policy
            ):
                skipped_initial_pol = True
                continue
            policies.append(p_dict)

        learned = dict(getattr(eff_settings, "LEARNED_RULES", None) or {})
        keywords = dict(getattr(eff_settings, "KEYWORD_RULES", None) or {})
        ext_cats = copy.deepcopy(
            dict(getattr(eff_settings, "EXTENSION_CATEGORIES", None) or {})
        )

        # Remove pre-edit rule when editing an existing non-policy rule
        if self.initial_pattern:
            if self.initial_kind == "learned":
                learned.pop(self.initial_pattern, None)
            elif self.initial_kind == "keyword":
                keywords.pop(self.initial_pattern, None)

        kind = draft["kind"]
        match_mode = draft["match_mode"]
        is_compound = match_mode != "simple"
        has_flags = bool(draft["negate"] or draft["regex"] or draft["case_sensitive"])
        wants_policy = bool(
            kind == "policy"
            or is_compound
            or has_flags
            or (
                kind in ("keyword", "learned", "extension")
                and (draft["rename_pattern"] or draft["action"])
            )
        )
        draft_target = draft["target"] or "__draft_target__"
        sentinel_key = draft["pattern"] or "__draft__"
        draft_kind = "policy" if wants_policy else kind

        if wants_policy:
            policies.append(self._build_draft_policy_dict(draft))
        elif kind == "learned":
            if draft["pattern"]:
                learned[draft["pattern"]] = draft_target
        elif kind == "extension":
            exts = self._parse_extension_patterns(draft["pattern"])
            if exts:
                ext_cats["__draft_ext__"] = exts
                sentinel_key = "__draft_ext__"
        else:
            if draft["pattern"]:
                keywords[draft["pattern"]] = draft_target

        preview_settings = SimpleNamespace(
            POLICIES=policies,
            LEARNED_RULES=learned,
            KEYWORD_RULES=keywords,
            EXTENSION_CATEGORIES=ext_cats,
        )
        return preview_settings, draft_kind, sentinel_key

    def _explain_draft_shadowing(
        self,
        draft: dict[str, Any],
        s_root: str,
        rel_p: str,
        doc_text: str,
        status_tag: str | None,
        eff_settings: Any,
    ) -> str | None:
        """Check whether a higher-priority active rule shadows the draft on ``rel_p``."""
        import os

        from app.core.metadata import explain_file_routing

        if eff_settings is None:
            return None
        preview_settings, draft_kind, sentinel_key = self._build_draft_preview_settings(
            draft, eff_settings
        )
        abs_p = (
            os.path.abspath(os.path.join(s_root, rel_p))
            if s_root
            else os.path.abspath(rel_p)
        )
        exp = explain_file_routing(
            rel_p,
            preview_settings,
            doc_text=doc_text,
            status_match=status_tag,
            abs_file_path=abs_p,
            extract_text=False,
            check_extension_categories=True,
            include_default_extension_categories=False,
        )
        if exp.halted and exp.winning_rule is None:
            return f"Shadowed: halted by higher-priority rule '{exp.halted_by}' before draft executes."
        if exp.winning_rule is not None:
            winner = exp.winning_rule
            is_draft_winner = (
                (draft_kind == "policy" and winner.is_draft)
                or (
                    draft_kind in ("learned", "keyword")
                    and winner.rule_kind == draft_kind
                    and winner.rule_key == sentinel_key
                )
                or (
                    draft_kind == "extension"
                    and winner.rule_kind == "extension"
                    and winner.rule_key == sentinel_key
                )
            )
            if not is_draft_winner:
                dest = winner.target_path or winner.action or "(action)"
                return (
                    f"Shadowed on '{rel_p}' by higher-priority {winner.tier} rule "
                    f"'{winner.rule_label}' -> {dest}"
                )
        return None

    def _explain_selected_draft_clauses(
        self,
        draft: dict[str, Any],
        s_root: str,
        rel_p: str,
        *,
        text_cache: dict[str, str] | None = None,
        new_cache_entries: dict[str, str] | None = None,
        eff_settings: Any = None,
        eff_db: Any = None,
        eff_base: str | None = None,
    ) -> tuple[dict[int, Any], str, str | None]:
        """Evaluate per-clause traces for the draft rule on a selected sample file."""
        import os
        import re

        from app.core.network_guard import block_external_network
        from app.core.policy_engine import PolicyEngine

        with block_external_network("inline rule clause explanation"):
            doc_text = self._get_item_text(
                s_root,
                rel_p,
                text_cache=text_cache,
                new_cache_entries=new_cache_entries,
                eff_settings=eff_settings,
                eff_db=eff_db,
                eff_base=eff_base,
            )
            status_re = (
                re.match(r"^\[STATUS:(.*?)\]$", doc_text.strip()) if doc_text else None
            )
            status_tag = status_re.group(0) if status_re else None

            row_traces: dict[int, Any] = {}
            if draft["match_mode"] != "simple" and draft["conditions"]:
                abs_p = (
                    os.path.abspath(os.path.join(s_root, rel_p))
                    if s_root
                    else os.path.abspath(rel_p)
                )
                pol_dict = self._build_draft_policy_dict(draft)
                exp = PolicyEngine.explain_policy(
                    pol_dict,
                    rel_p,
                    doc_text,
                    status_tag,
                    abs_file_path=abs_p,
                )
                row_indices: list[int] = list(draft.get("clause_row_indices") or [])
                for pos, row_idx in enumerate(row_indices):
                    if pos < len(exp.clauses):
                        row_traces[row_idx] = exp.clauses[pos]
            return row_traces, doc_text, status_tag

    @work(thread=True, exclusive=True, group="workspace-discovery")
    def _discover_workspace_worker(
        self,
        eff_settings: Any,
        eff_base: str | None,
        eff_sources: list[str] | None,
    ) -> None:
        """Discover candidate workspace files off the UI thread."""
        worker = get_current_worker()
        if worker.is_cancelled:
            return
        discovered = self._discover_workspace_files(
            settings=eff_settings,
            base_dir=eff_base,
            source_dirs=eff_sources,
        )
        total_discovered = max(
            len(discovered),
            int(getattr(self, "_total_discovered_files", len(discovered))),
        )
        if worker.is_cancelled:
            return
        self.dispatch_to_ui(
            self._apply_discovered_workspace_files, discovered, total_discovered
        )

    def _apply_discovered_workspace_files(
        self,
        discovered: list[tuple[str, str, str]],
        total_discovered: int | None = None,
    ) -> None:
        """Populate sample file options on the UI thread after background discovery completes."""
        if not self.is_attached:
            return
        self._workspace_items = list(discovered)
        self._total_discovered_files = (
            len(discovered) if total_discovered is None else int(total_discovered)
        )
        self._sample_options_seeded = True
        self._workspace_discovery_done = True
        with contextlib.suppress(NoMatches):
            sel_sample = self.query_one("#select-sample-file", Select)
            options = [(rel_p, item_id) for item_id, _s, rel_p in self._workspace_items]
            sel_sample.set_options(options)
            sel_sample.disabled = False
        self._refresh_preview(announce_change=False)

    @work(thread=True, exclusive=True, group="rule-preview")
    def _evaluate_preview_worker(
        self,
        generation: int,
        draft: dict[str, Any],
        selected_item: str | None,
        workspace_items: list[tuple[str, str, str]],
        text_cache_snapshot: dict[str, str],
        eff_settings: Any,
        eff_db: Any,
        eff_base: str | None,
        announce_change: bool,
    ) -> None:
        """Evaluate workspace matches off the UI thread and dispatch results if still current."""
        worker = get_current_worker()
        new_cache_entries: dict[str, str] = {}
        match_count = 0
        matched_samples: list[str] = []
        first_matched_tuple: tuple[str, str] | None = None
        selected_hit: bool | None = None
        selected_rel_path: str | None = None
        selected_tuple: tuple[str, str] | None = None

        for item_id, s_root, rel_p in workspace_items:
            if worker.is_cancelled or generation != self._preview_generation:
                return
            is_hit = self._matches_draft(
                draft,
                s_root,
                rel_p,
                text_cache=text_cache_snapshot,
                new_cache_entries=new_cache_entries,
                eff_settings=eff_settings,
                eff_db=eff_db,
                eff_base=eff_base,
            )
            if is_hit:
                match_count += 1
                if len(matched_samples) < 4:
                    matched_samples.append(rel_p)
                if first_matched_tuple is None:
                    first_matched_tuple = (s_root, rel_p)
            if selected_item is not None and item_id == selected_item:
                selected_hit = is_hit
                selected_rel_path = rel_p
                selected_tuple = (s_root, rel_p)

        if worker.is_cancelled or generation != self._preview_generation:
            return

        clause_traces_by_row: dict[int, Any] = {}
        shadow_warning: str | None = None

        if selected_tuple is not None:
            sel_root, sel_rel = selected_tuple
            clause_traces_by_row, sel_doc_text, sel_status_tag = (
                self._explain_selected_draft_clauses(
                    draft,
                    sel_root,
                    sel_rel,
                    text_cache=text_cache_snapshot,
                    new_cache_entries=new_cache_entries,
                    eff_settings=eff_settings,
                    eff_db=eff_db,
                    eff_base=eff_base,
                )
            )
            if selected_hit:
                shadow_warning = self._explain_draft_shadowing(
                    draft,
                    sel_root,
                    sel_rel,
                    sel_doc_text,
                    sel_status_tag,
                    eff_settings,
                )
        elif first_matched_tuple is not None:
            fm_root, fm_rel = first_matched_tuple
            fm_text = self._get_item_text(
                fm_root,
                fm_rel,
                text_cache=text_cache_snapshot,
                new_cache_entries=new_cache_entries,
                eff_settings=eff_settings,
                eff_db=eff_db,
                eff_base=eff_base,
            )
            import re

            status_re = (
                re.match(r"^\[STATUS:(.*?)\]$", fm_text.strip()) if fm_text else None
            )
            fm_status = status_re.group(0) if status_re else None
            shadow_warning = self._explain_draft_shadowing(
                draft,
                fm_root,
                fm_rel,
                fm_text,
                fm_status,
                eff_settings,
            )

        if worker.is_cancelled or generation != self._preview_generation:
            return

        self.dispatch_to_ui(
            self._apply_preview_result,
            generation,
            match_count,
            len(workspace_items),
            selected_rel_path,
            selected_hit,
            new_cache_entries,
            announce_change,
            matched_samples,
            clause_traces_by_row,
            shadow_warning,
        )

    def _apply_preview_result(
        self,
        generation: int,
        match_count: int,
        total_files: int,
        selected_rel_path: str | None,
        selected_hit: bool | None,
        new_cache_entries: dict[str, str],
        announce_change: bool,
        matched_samples: list[str] | None = None,
        clause_traces_by_row: dict[int, Any] | None = None,
        shadow_warning: str | None = None,
    ) -> None:
        """Merge extracted text cache and update preview status, clause badges, and warnings on the UI thread."""
        if not self.is_attached:
            return
        if new_cache_entries:
            self._text_cache.update(new_cache_entries)
        if generation != self._preview_generation:
            return

        try:
            lbl = self.query_one("#lbl-rule-preview", Label)
        except NoMatches:
            return

        if selected_rel_path is not None and selected_hit is not None:
            if selected_hit:
                msg = f"✓ MATCH on '{selected_rel_path}' | Workspace matches: {match_count} of {total_files} file(s)"
                state = "match"
            else:
                msg = f"✗ NO MATCH on '{selected_rel_path}' | Workspace matches: {match_count} of {total_files} file(s)"
                state = "no-match"
        elif total_files > 0:
            msg = f"Workspace matches: {match_count} of {total_files} file(s)"
            state = "neutral"
        else:
            msg = "No workspace files available to preview."
            state = "neutral"

        self._set_preview_label(
            lbl,
            msg,
            state=state,
            announce_change=announce_change and not self._suppress_preview_announce,
        )

        # Update live per-clause pass/fail badges
        if clause_traces_by_row:
            with contextlib.suppress(NoMatches):
                clauses_list = self.query_one("#compound-clauses-list", Vertical)
                for row in clauses_list.query(_PolicyClauseRow):
                    row.set_trace_badge(clause_traces_by_row.get(row.row_index))
        else:
            self._clear_clause_badges()

        # Render shadowing warning, compact matched file sample, and truncation notice
        detail_lines: list[str] = []
        if shadow_warning:
            detail_lines.append(f"⚠ {shadow_warning}")
        samples = matched_samples or []
        if samples:
            shown = ", ".join(samples[:3])
            extra = f" (+{match_count - 3} more)" if match_count > 3 else ""
            detail_lines.append(f"Matched sample: {shown}{extra}")
        if self._total_discovered_files > self.MAX_WORKSPACE_PREVIEW_FILES:
            detail_lines.append(
                f"Preview truncated: evaluated first {self.MAX_WORKSPACE_PREVIEW_FILES} "
                f"of {self._total_discovered_files} discovered workspace files."
            )
        self._set_preview_details(detail_lines, is_warning=bool(shadow_warning))

    def _refresh_preview(
        self, announce_change: bool = False, *, debounce: bool = False
    ) -> None:
        """Validate syntax synchronously, then schedule background workspace match evaluation."""
        try:
            lbl = self.query_one("#lbl-rule-preview", Label)
        except _UI_QUERY_ERRORS:
            return

        generation = self._cancel_pending_preview()
        self._suppress_preview_announce = False
        draft = self._read_draft_state()

        # Validate regex or metadata expression synchronously so user gets live syntax/ReDoS feedback
        syntax_error = self._validate_draft_syntax(draft)
        if syntax_error is not None:
            self._clear_clause_badges()
            self._set_preview_details([])
            self._set_preview_label(
                lbl, syntax_error, state="no-match", announce_change=announce_change
            )
            return

        if not self._workspace_discovery_done:
            self._clear_clause_badges()
            self._set_preview_details([])
            self._set_preview_label(
                lbl,
                "Scanning workspace files for sample preview...",
                state="loading",
                announce_change=False,
            )
            return

        selected_item: str | None = None
        try:
            sel_val = self.query_one("#select-sample-file", Select).value
            if not _is_select_blank(sel_val):
                selected_item = str(sel_val)
        except _UI_QUERY_ERRORS:
            selected_item = None

        pattern = draft["pattern"]
        kind = draft["kind"]
        pol_type = draft["policy_type"]
        is_compound = draft["match_mode"] != "simple"
        conditions = draft["conditions"]

        total_files = len(self._workspace_items)
        has_testable_input = (
            bool(conditions)
            if is_compound
            else bool(
                pattern or (kind == "policy" and pol_type in ("unarchive", "duplicate"))
            )
        )
        if not has_testable_input:
            self._clear_clause_badges()
            trunc_lines = (
                [
                    f"Preview truncated: evaluated first {self.MAX_WORKSPACE_PREVIEW_FILES} "
                    f"of {self._total_discovered_files} discovered workspace files."
                ]
                if self._total_discovered_files > self.MAX_WORKSPACE_PREVIEW_FILES
                else []
            )
            self._set_preview_details(trunc_lines)
            if selected_item:
                disp = selected_item.split("::", 1)[-1]
                msg = f"Enter a pattern to test against '{disp}' ({total_files} workspace file(s))."
            elif total_files > 0:
                msg = f"Select a sample file or enter a pattern ({total_files} workspace file(s))."
            else:
                msg = "No active workspace folder loaded for sample preview."
            self._set_preview_label(
                lbl, msg, state="neutral", announce_change=announce_change
            )
            return

        if total_files == 0:
            self._clear_clause_badges()
            self._set_preview_details([])
            self._set_preview_label(
                lbl,
                "No workspace files available to preview.",
                state="neutral",
                announce_change=announce_change,
            )
            return

        file_word = "file" if total_files == 1 else "files"
        self._set_preview_label(
            lbl,
            f"Evaluating preview across {total_files} workspace {file_word}...",
            state="loading",
            announce_change=False,
        )

        if debounce:

            def _run_debounced() -> None:
                self._preview_debounce_timer = None
                if not self.is_attached or generation != self._preview_generation:
                    return
                self._launch_preview_worker(
                    generation=generation,
                    draft=draft,
                    selected_item=selected_item,
                    announce_change=announce_change,
                )

            self._preview_debounce_timer = self.set_timer(
                self.PREVIEW_DEBOUNCE_SECONDS, _run_debounced
            )
        else:
            self._launch_preview_worker(
                generation=generation,
                draft=draft,
                selected_item=selected_item,
                announce_change=announce_change,
            )

    def on_mount(self) -> None:
        """Focus initial input on mount, seed compound clause if needed, and start background workspace discovery."""
        super().on_mount()
        try:
            clauses_list = self.query_one("#compound-clauses-list", Vertical)
            if (
                self.initial_match_mode != "simple"
                and not list(clauses_list.query(_PolicyClauseRow))
                and not self._nested_groups
            ):
                self.add_clause_row()
        except NoMatches:
            return

        self._mounted_ready = True
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            self._baseline_draft = self._normalized_draft_snapshot()
        if self.focused is None:
            with contextlib.suppress(NoMatches):
                self.query_one("#input-rule-pattern", Input).focus()

        if not self._sample_options_seeded:
            active_app: Any = None
            with contextlib.suppress(ScreenStackError, AttributeError):
                active_app = self.app
            eff_settings = self.settings or getattr(active_app, "settings", None)
            eff_base = self.base_dir or getattr(active_app, "base_dir", None)
            eff_sources = self.source_dirs or getattr(active_app, "source_dirs", None)
            self._discover_workspace_worker(eff_settings, eff_base, eff_sources)
        else:
            self._workspace_discovery_done = True
            self._refresh_preview(announce_change=False)

    def on_unmount(self) -> None:
        """Cancel any pending preview debounce timers or in-flight workers on unmount."""
        self._cancel_pending_preview()

    def _sync_rule_kind_visibility(self, raw_value: object) -> None:
        """Show or hide policy-specific fields based on rule category value."""
        kind_str = self.initial_kind if _is_select_blank(raw_value) else str(raw_value)
        with contextlib.suppress(NoMatches):
            pol_box = self.query_one("#policy-fields-container", Vertical)
            if kind_str == "policy":
                pol_box.remove_class("hidden")
            else:
                pol_box.add_class("hidden")

    def _sync_match_mode_visibility(self, raw_value: object) -> None:
        """Show or hide the compound clause builder based on match mode value."""
        mode = (
            self.initial_match_mode if _is_select_blank(raw_value) else str(raw_value)
        )
        try:
            section = self.query_one("#compound-clauses-section", Vertical)
            clauses_list = self.query_one("#compound-clauses-list", Vertical)
        except NoMatches:
            return
        if mode == "simple":
            section.add_class("hidden")
        else:
            section.remove_class("hidden")
            if (
                not list(clauses_list.query(_PolicyClauseRow))
                and not self._nested_groups
            ):
                seed_val = ""
                with contextlib.suppress(NoMatches):
                    seed_val = self.query_one(
                        "#input-rule-pattern", Input
                    ).value.strip()
                seed_clause = (
                    {"field": "name", "operator": "contains", "value": seed_val}
                    if seed_val
                    else None
                )
                self.add_clause_row(clause=seed_clause)

    def add_clause_row(self, clause: dict[str, Any] | None = None) -> _PolicyClauseRow:
        """Mount a new condition clause row inside the compound clauses list."""
        clauses_list = self.query_one("#compound-clauses-list", Vertical)
        row = _PolicyClauseRow(self._next_clause_idx, clause=clause)
        self._next_clause_idx += 1
        clauses_list.mount(row)
        return row

    def remove_last_clause_row(self) -> None:
        """Remove the last mounted condition clause row if more than zero exist."""
        clauses_list = self.query_one("#compound-clauses-list", Vertical)
        rows = list(clauses_list.query(_PolicyClauseRow))
        if rows:
            rows[-1].remove()

    def _show_validation_error(
        self,
        message: str,
        *,
        announce_message: str | None = None,
        notify_message: str | None = None,
    ) -> None:
        """Display an inline validation error, announce it assertively, and optionally notify."""
        self._suppress_preview_announce = True
        err_lbl = self.query_one("#lbl-rule-error", Label)
        err_lbl.update(message)
        err_lbl.add_class("visible")
        self.announce(
            message if announce_message is None else announce_message,
            priority="assertive",
        )
        if notify_message is not None and hasattr(self.app, "notify"):
            self.app.notify(notify_message, severity="error")

    def _save_policy_candidate(
        self,
        *,
        pol_type: str,
        expression: str,
        target: str,
        priority: int,
        halting: bool,
        normalized_action: str | None,
        rename_pattern: str,
        negate: bool,
        is_regex: bool,
        case_sensitive: bool,
        match_mode: str | None = None,
        conditions: list[dict[str, Any]] | None = None,
    ) -> None:
        """Assemble, validate, and dismiss with a simple or compound policy candidate."""
        from app.config import Settings

        candidate_pol: dict[str, Any] = (
            copy.deepcopy(self.initial_policy)
            if isinstance(self.initial_policy, dict)
            else {}
        )
        candidate_pol.update(
            {
                "type": pol_type,
                "expression": expression,
                "target_path": target,
                "priority": priority,
                "halting": halting,
                "enabled": self.initial_enabled,
            }
        )
        if match_mode is not None and conditions is not None:
            candidate_pol["match_mode"] = match_mode
            candidate_pol["conditions"] = conditions
        else:
            candidate_pol.pop("match_mode", None)
            candidate_pol.pop("conditions", None)

        if normalized_action:
            candidate_pol["action"] = normalized_action
        else:
            candidate_pol.pop("action", None)
        if rename_pattern:
            candidate_pol["rename_pattern"] = rename_pattern
        else:
            candidate_pol.pop("rename_pattern", None)
        if negate:
            candidate_pol["negate"] = True
        else:
            candidate_pol.pop("negate", None)
        if is_regex:
            candidate_pol["regex"] = True
        else:
            candidate_pol.pop("regex", None)
        if case_sensitive:
            candidate_pol["case_sensitive"] = True
        else:
            candidate_pol.pop("case_sensitive", None)

        try:
            validated_list = Settings.validate_policies([candidate_pol])
            validated_pol = dict(validated_list[0])
        except (
            ValueError,
            TypeError,
            KeyError,
            RuntimeError,
            SortifyBaseError,
        ) as exc:
            self._show_validation_error(
                f"Invalid policy: {exc}", notify_message=str(exc)
            )
            return

        self.dismiss(
            {
                "kind": "policy",
                "is_policy": True,
                "type": str(validated_pol.get("type", pol_type)),
                "pattern": str(validated_pol.get("expression", expression)),
                "target": str(validated_pol.get("target_path", target)),
                "rename_pattern": str(validated_pol.get("rename_pattern", "") or ""),
                "priority": int(validated_pol.get("priority", priority)),
                "policy": validated_pol,
            }
        )

    @on(Button.Pressed, "#btn-add-clause")
    def _on_add_clause_pressed(self) -> None:
        """Handle Add Clause button press."""
        from app.core.policy_engine import MAX_CONDITION_CLAUSES

        clauses_list = self.query_one("#compound-clauses-list", Vertical)
        if len(list(clauses_list.query(_PolicyClauseRow))) >= MAX_CONDITION_CLAUSES:
            self._show_validation_error(
                f"Cannot exceed {MAX_CONDITION_CLAUSES} condition clauses per rule."
            )
            return
        self.add_clause_row()
        self.announce("Added condition clause row.")
        if self._mounted_ready:
            self._refresh_preview(announce_change=False)

    @on(Button.Pressed, "#btn-remove-clause")
    def _on_remove_clause_pressed(self) -> None:
        """Handle Remove Clause button press."""
        clauses_list = self.query_one("#compound-clauses-list", Vertical)
        rows = list(clauses_list.query(_PolicyClauseRow))
        if len(rows) <= 1 and not self._nested_groups:
            self._show_validation_error(
                "Compound rules require at least one condition clause."
            )
            return
        self.remove_last_clause_row()
        self.announce("Removed last condition clause row.")
        if self._mounted_ready:
            self._refresh_preview(announce_change=False)

    @on(Select.Changed, "#sel-rule-match-mode")
    def _on_match_mode_changed(self, event: Select.Changed) -> None:
        """Show or hide the compound clause builder when match mode changes."""
        self._sync_match_mode_visibility(event.value)
        self._refresh_preview(announce_change=self._mounted_ready)

    @on(Select.Changed, "#select-rule-kind")
    def _on_rule_kind_changed(self, event: Select.Changed) -> None:
        """Show or hide policy-specific fields when switching rule category."""
        self._sync_rule_kind_visibility(event.value)
        self._refresh_preview(announce_change=self._mounted_ready)

    @on(Select.Changed, "#select-policy-type")
    @on(Select.Changed, "#select-sample-file")
    @on(Select.Changed, ".clause-field-select")
    @on(Select.Changed, ".clause-op-select")
    def _on_preview_select_changed(self, event: Select.Changed) -> None:
        """Re-evaluate sample preview when policy type, clause dropdown, or sample file selection changes."""
        sel_id = event.select.id or ""
        if sel_id.startswith(("sel-clause-field-", "sel-clause-op-")):
            for ancestor in event.select.ancestors:
                if isinstance(ancestor, _PolicyClauseRow):
                    pending_val = ancestor._pending_initial_select_values.pop(
                        sel_id, None
                    )
                    if sel_id.startswith("sel-clause-field-") and not _is_select_blank(
                        event.value
                    ):
                        ancestor.sync_field_controls(str(event.value))
                    if pending_val is not None and str(event.value) == pending_val:
                        return
                    break
        self._refresh_preview(announce_change=self._mounted_ready)

    @on(Input.Changed, "#input-rule-pattern")
    @on(Input.Changed, "#input-rule-target")
    @on(Input.Changed, "#input-policy-priority")
    @on(Input.Changed, "#input-policy-action")
    @on(Input.Changed, ".clause-val-input")
    def _on_preview_input_changed(self, event: Input.Changed) -> None:
        """Validate syntax immediately and debounce background sample preview evaluation."""
        inp_id = event.input.id or ""
        if inp_id.startswith("input-clause-val-"):
            for ancestor in event.input.ancestors:
                if isinstance(ancestor, _PolicyClauseRow):
                    pending_val = ancestor._pending_initial_input_value
                    ancestor._pending_initial_input_value = None
                    if pending_val is not None and event.value == pending_val:
                        return
                    break
        self._refresh_preview(announce_change=self._mounted_ready, debounce=True)

    @on(Checkbox.Changed)
    def _on_preview_checkbox_changed(self, event: Checkbox.Changed) -> None:
        """Re-evaluate preview when rule or clause checkboxes toggle."""
        self._refresh_preview(announce_change=False)

    @on(Button.Pressed, "#btn-save-rule")
    def action_save(self) -> None:
        """Validate inputs and dismiss modal with keyword rule or policy definition."""
        from app.core.path_utils import ILLEGAL_PATH_CHARS_SET, validate_target_path
        from app.core.pattern_formatter import PatternTokenFormatter
        from app.core.policy_engine import (
            PolicyEngine,
            summarize_policy_conditions,
            validate_policy_conditions,
            validate_safe_regex,
        )

        draft = self._read_draft_state()
        kind = draft["kind"]
        match_mode = draft["match_mode"]
        negate = draft["negate"]
        is_regex = draft["regex"]
        case_sensitive = draft["case_sensitive"]
        pattern = draft["pattern"]
        target = draft["target"]
        rename_pat = draft["rename_pattern"]

        if rename_pat:
            if (
                "/" in rename_pat
                or "\\" in rename_pat
                or ".." in rename_pat
                or "\x00" in rename_pat
                or any(ch in ILLEGAL_PATH_CHARS_SET for ch in rename_pat)
            ):
                msg = (
                    "Rename template cannot contain path separators, '..', null bytes, "
                    "or illegal filename characters."
                )
                self._show_validation_error(msg, notify_message=msg)
                return
            preview_fn = PatternTokenFormatter.format_pattern(
                rename_pat,
                metadata={
                    "date": "2026-01-15",
                    "category": "sample",
                    "original": "document",
                    "stem": "document",
                    "extension": ".pdf",
                },
                seq=1,
                fallback_original="",
            )
            if not preview_fn or "/" in preview_fn or "\\" in preview_fn:
                msg = (
                    f"Rename template '{rename_pat}' does not produce a valid filename."
                )
                self._show_validation_error(msg, notify_message=msg)
                return

        is_compound = match_mode != "simple"
        has_policy_flags = bool(negate or is_regex or case_sensitive)
        wants_policy = bool(
            kind == "policy"
            or is_compound
            or has_policy_flags
            or (
                kind in ("keyword", "learned", "extension")
                and (rename_pat or draft["action"])
            )
        )

        if not wants_policy:
            if not pattern:
                self._show_validation_error("Rule pattern/keyword cannot be empty.")
                return

            if kind == "extension" and not self._parse_extension_patterns(pattern):
                self._show_validation_error("Extension list cannot be empty.")
                return

            if not target:
                self._show_validation_error("Target folder cannot be empty.")
                return

            try:
                if "{" in target and "}" in target:
                    if kind == "extension":
                        raise ValueError(
                            "Extension rules do not support template tokens in target folder paths."
                        )
                    PatternTokenFormatter.format_target_path(
                        target,
                        metadata={
                            "date": "2026-01-15",
                            "category": "sample",
                            "original": "document",
                            "stem": "document",
                            "extension": ".pdf",
                        },
                        seq=1,
                    )
                else:
                    validate_target_path(target, keyword=pattern)
            except (
                ValueError,
                TypeError,
                KeyError,
                OSError,
                RuntimeError,
                SortifyBaseError,
            ) as exc:
                self._show_validation_error(
                    f"Invalid path: {exc}",
                    announce_message=f"Invalid target path: {exc}",
                    notify_message=str(exc),
                )
                return

            self.dismiss(
                {
                    "kind": kind,
                    "type": kind,
                    "pattern": pattern,
                    "target": target,
                    "rename_pattern": "",
                    "is_policy": False,
                }
            )
            return

        # Policy validation (explicit Policy Rule category or promoted via compound/flags/rename_pattern)
        pol_type = draft["policy_type"] if kind == "policy" else "keyword"
        action_raw = draft["action"]

        try:
            if (
                kind != "policy"
                and self.initial_policy is None
                and draft["priority_raw"] in ("", "0")
            ):
                prio_int = 75
            else:
                prio_int = int(draft["priority_raw"] or "0")
        except ValueError:
            self._show_validation_error("Policy priority must be a valid integer.")
            return

        normalized_action: str | None = None
        if action_raw:
            if not PolicyEngine.validate_policy_action(action_raw):
                supported = ", ".join(sorted(PolicyEngine.SUPPORTED_ACTIONS))
                msg = f"Unsupported policy action '{action_raw}'. Supported actions: {supported}."
                self._show_validation_error(msg, notify_message=msg)
                return
            normalized_action = str(action_raw).strip().lower()
        elif pol_type == "unarchive":
            normalized_action = "unarchive"
        elif pol_type == "duplicate" and not target:
            normalized_action = "trash"

        halting = draft["halting"] if kind == "policy" else False

        if not is_compound:
            if not pattern and pol_type == "duplicate":
                pattern = "*"

            if (
                not pattern
                and pol_type not in ("unarchive", "duplicate")
                and normalized_action not in ("trash", "unarchive")
            ):
                msg = (
                    "Policy expression cannot be empty."
                    if kind == "policy"
                    else "Rule pattern/keyword cannot be empty."
                )
                self._show_validation_error(msg)
                return

            if is_regex and pattern:
                try:
                    validate_safe_regex(pattern, case_sensitive=case_sensitive)
                except ValueError as exc:
                    self._show_validation_error(f"Invalid regex: {exc}")
                    return

            if kind != "policy" and self.initial_policy is None:
                pol_type = (
                    "pattern"
                    if (
                        is_regex
                        or "*" in pattern
                        or "?" in pattern
                        or pattern.startswith(".")
                    )
                    else "keyword"
                )
            elif is_regex and pol_type == "keyword" and self.initial_policy is None:
                pol_type = "pattern"

            self._save_policy_candidate(
                pol_type=pol_type,
                expression=pattern,
                target=target,
                priority=prio_int,
                halting=halting,
                normalized_action=normalized_action,
                rename_pattern=rename_pat,
                negate=negate,
                is_regex=is_regex,
                case_sensitive=case_sensitive,
            )
            return

        # Compound condition validation
        clauses_list = self.query_one("#compound-clauses-list", Vertical)
        rows = list(clauses_list.query(_PolicyClauseRow))
        raw_conditions: list[dict[str, Any]] = [
            row.to_condition_dict() for row in rows
        ] + copy.deepcopy(self._nested_groups)

        if not raw_conditions:
            self._show_validation_error(
                "Compound rules require at least one condition clause."
            )
            return

        try:
            validated_conditions = validate_policy_conditions(raw_conditions)
        except ValueError as exc:
            self._show_validation_error(f"Invalid condition: {exc}")
            return

        auto_summary = summarize_policy_conditions(
            validated_conditions,
            match_mode=match_mode,
            negate=negate,
        )
        effective_pattern = (
            auto_summary
            if (not pattern or pattern == self._initial_auto_summary)
            else pattern
        )

        has_pattern_clause = any(
            isinstance(c, dict)
            and (
                c.get("field") in {"extension", "path"}
                or c.get("operator") in {"glob", "regex"}
            )
            for c in validated_conditions
        )
        default_type = "pattern" if (has_pattern_clause or is_regex) else "keyword"
        eff_pol_type = (
            default_type
            if (
                kind != "policy"
                or (self.initial_policy is None and pol_type == "keyword")
            )
            else pol_type
        )

        self._save_policy_candidate(
            pol_type=eff_pol_type,
            expression=effective_pattern,
            target=target,
            priority=prio_int,
            halting=halting,
            normalized_action=normalized_action,
            rename_pattern=rename_pat,
            negate=negate,
            is_regex=is_regex,
            case_sensitive=case_sensitive,
            match_mode=match_mode,
            conditions=validated_conditions,
        )

    @on(Input.Submitted, "#input-rule-pattern")
    @on(Input.Submitted, "#input-rule-target")
    @on(Input.Submitted, "#input-rule-rename-pattern")
    @on(Input.Submitted, "#input-policy-priority")
    @on(Input.Submitted, "#input-policy-action")
    @on(Input.Submitted, ".clause-val-input")
    def _on_rule_input_submitted(self) -> None:
        """Submit the rule form when pressing Enter inside any rule or clause text input."""
        self.action_save()

    @staticmethod
    def _build_unsaved_modal() -> UnsavedChangesModal:
        """Build the unsaved-changes confirmation dialog for RuleEditModal."""
        return UnsavedChangesModal(
            title="Unsaved Rule Changes",
            info_message="You have unsaved edits in Rule Editor.",
            warning_message=(
                "Choose Save & Close to apply them, Discard Changes to close without saving, "
                "or Keep Editing to stay in Rule Editor."
            ),
            info_widget_id="lbl-unsaved-rule-info",
            warning_widget_id="lbl-unsaved-rule-warning",
            announcement_text=(
                "Unsaved rule changes. Choose Save & Close, Discard Changes, or Keep Editing."
            ),
        )

    def _dismiss_cancelled(
        self, message: str = "Cancelled rule editing dialog."
    ) -> None:
        """Announce cancellation and dismiss RuleEditModal with None."""
        self.announce(message)
        self.dismiss(None)

    @on(Button.Pressed, "#btn-cancel-edit-rule")
    def action_cancel_button(self) -> None:
        """Cancel on Cancel button, prompting confirmation if edits are unsaved."""
        self._confirm_or_dismiss_unsaved(
            has_unsaved=self._has_unsaved_changes,
            modal_factory=self._build_unsaved_modal,
            on_save=self.action_save,
            on_dismiss=lambda: self._dismiss_cancelled("Cancelled rule editing."),
            keep_editing_announcement="Returned to rule editor with edits intact.",
        )

    def action_cancel(self) -> None:
        """Cancel on Escape, prompting confirmation if edits are unsaved."""
        self._confirm_or_dismiss_unsaved(
            has_unsaved=self._has_unsaved_changes,
            modal_factory=self._build_unsaved_modal,
            on_save=self.action_save,
            on_dismiss=lambda: self._dismiss_cancelled(
                "Cancelled rule editing dialog."
            ),
            keep_editing_announcement="Returned to rule editor with edits intact.",
        )


class DeleteRuleConfirmModal(ResponsiveModalScreen[bool]):
    """Confirmation modal screen for deleting a rule."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel deletion", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .delete-confirm-box {
        width: 80%;
        max-width: 60;
    }
    Button:focus {
        border: heavy $accent;
        text-style: bold;
    }
    """

    def __init__(self, rule_pattern: str):
        super().__init__()
        self.rule_pattern = rule_pattern

    def compose(self) -> ComposeResult:
        """Compose confirmation dialog children."""
        with ModalBox(classes="delete-confirm-box modal-box"):
            yield Heading(
                "Confirm Delete Rule",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Vertical(classes="modal-body"):
                yield Label(
                    f"Are you sure you want to delete rule '{self.rule_pattern}'?\n"
                    "This action cannot be undone.",
                    id="lbl-delete-confirm-text",
                )
            with Horizontal(classes="button-row"):
                btn_cancel = Button("Cancel", id="btn-cancel-delete", variant="default")
                btn_cancel.tooltip = "Cancel and keep this rule"
                yield btn_cancel
                btn_delete = Button("Delete", id="btn-confirm-delete", variant="error")
                btn_delete.tooltip = "Permanently remove this rule"
                yield btn_delete

    def on_mount(self) -> None:
        """Focus cancel button by default to avoid accidental deletion."""
        super().on_mount()
        self.query_one("#btn-cancel-delete", Button).focus()

    @on(Button.Pressed, "#btn-confirm-delete")
    def action_confirm_delete(self) -> None:
        """Confirm deletion."""
        self.announce(f"Confirmed deletion of rule '{self.rule_pattern}'.")
        self.dismiss(True)

    @on(Button.Pressed, "#btn-cancel-delete")
    def action_cancel_button(self) -> None:
        """Cancel deletion."""
        self.announce(f"Cancelled deletion of rule '{self.rule_pattern}'.")
        self.dismiss(False)

    def action_cancel(self) -> None:
        """Cancel on Escape."""
        self.announce("Cancelled delete rule dialog.")
        self.dismiss(False)


class ActiveRuleManagerModal(_CancelToCloseMixin, ResponsiveModalScreen[bool]):
    """Dedicated modal screen for viewing, adding, editing, toggling, and deleting rules."""

    AUTO_FOCUS = "#rules-table"

    CHARACTER_TRIGGERED_ACTIONS: ClassVar[frozenset[str]] = frozenset(
        {
            "import_rules",
            "export_rules",
            "browse_templates",
        }
    )

    BINDINGS = [
        Binding("escape", "cancel", "Close manager", show=True),
        Binding("space", "toggle_rule", "Toggle Rule", show=False),
        Binding("enter", "edit_rule", "Edit Rule", show=False),
        Binding("delete", "delete_rule", "Delete Rule", show=False),
        Binding("ctrl+i", "import_rules(False)", "Import Rules", show=True),
        Binding("i", "import_rules(True)", "Import Rules", show=False),
        Binding("ctrl+e", "export_rules(False)", "Export Rules", show=True),
        Binding("e", "export_rules(True)", "Export Rules", show=False),
        Binding("ctrl+b", "browse_templates(False)", "Browse Templates", show=True),
        Binding("b", "browse_templates(True)", "Browse Templates", show=False),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .rule-manager-box {
        width: 96%;
        max-width: 118;
        min-width: 35;
        max-height: 94%;
    }
    #rule-scope-row {
        width: 100%;
        height: auto;
        margin-top: 0;
        margin-bottom: 0;
        align: left middle;
    }
    #lbl-rule-scope {
        width: auto;
        margin-right: 1;
        text-style: bold;
    }
    #select-rule-scope {
        width: 1fr;
    }
    #rule-toolbar {
        height: auto;
        width: 100%;
        margin-top: 0;
        margin-bottom: 0;
        align: left middle;
    }
    #status-filter-tabs {
        width: 1fr;
        height: auto;
        margin-right: 1;
    }
    #status-filter-tabs Button {
        min-width: 0;
        width: auto;
        height: 1;
        min-height: 1;
        border: none;
        padding: 0 1;
        margin: 0 1 0 0;
    }
    #inp-rule-filter {
        width: 100%;
        height: 1;
        min-height: 1;
        border: none;
        padding: 0 1;
        margin-top: 0;
        margin-bottom: 0;
    }
    #rule-test-bar {
        width: 100%;
        height: auto;
        margin-top: 0;
        margin-bottom: 0;
        align: left middle;
    }
    #lbl-rule-test-file {
        width: auto;
        margin-right: 1;
        text-style: bold;
    }
    #select-test-file {
        width: 1fr;
    }
    #btn-enable-all-disabled {
        width: auto;
        min-width: 0;
        height: 1;
        min-height: 1;
        border: none;
        padding: 0 1;
        margin: 0;
    }
    #rules-table {
        height: auto;
        max-height: 10;
        min-height: 6;
        margin-top: 0;
        margin-bottom: 0;
    }
    #rule-detail-pane {
        height: auto;
        padding: 0 1;
        margin-top: 1;
        margin-bottom: 0;
        border: round $primary-darken-2;
        background: $surface-darken-1;
    }
    #lbl-rule-detail-title {
        text-style: bold;
        color: $accent;
    }
    #rule-detail-step, #rule-detail-rename, #rule-detail-masking, #rule-detail-trace {
        height: auto;
    }
    #rule-detail-trace {
        color: $text;
        margin-top: 0;
    }
    #rule-detail-masking.detail-warning {
        color: $warning;
        text-style: bold;
    }
    .button-row {
        layout: grid;
        grid-size: 4;
        grid-columns: 1fr 1fr 1fr 1fr;
        grid-gutter: 0 1;
    }
    .button-row Button {
        width: 100%;
        min-width: 0;
        padding: 0 1;
        margin: 0;
    }
    Button:focus, DataTable:focus, Input:focus, Select:focus {
        border: heavy $accent;
        text-style: bold;
    }
    ActiveRuleManagerModal {
        &.compact .modal-title {
            margin-bottom: 0;
        }
        &.compact #rule-scope-row, &.narrow #rule-scope-row {
            layout: vertical;
            margin-bottom: 0;
        }
        &.compact #lbl-rule-scope, &.narrow #lbl-rule-scope {
            margin-right: 0;
        }
        &.compact #select-rule-scope, &.narrow #select-rule-scope {
            width: 100%;
        }
        &.compact #rule-toolbar, &.narrow #rule-toolbar {
            layout: vertical;
            margin-top: 0;
        }
        &.compact #status-filter-tabs, &.narrow #status-filter-tabs {
            width: 100%;
            margin-right: 0;
            margin-bottom: 0;
        }
        &.compact #status-filter-tabs Button, &.narrow #status-filter-tabs Button {
            min-width: 0;
            width: 1fr;
            padding: 0;
            margin: 0;
        }
        &.compact #inp-rule-filter, &.narrow #inp-rule-filter {
            width: 100%;
            margin-right: 0;
        }
        &.compact #rule-test-bar, &.narrow #rule-test-bar {
            layout: vertical;
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact #lbl-rule-test-file, &.narrow #lbl-rule-test-file {
            margin-right: 0;
        }
        &.compact #select-test-file, &.narrow #select-test-file {
            width: 100%;
        }
        &.compact #btn-enable-all-disabled, &.narrow #btn-enable-all-disabled {
            width: 100%;
            min-width: 0;
        }
        &.compact #rules-table {
            max-height: 7;
            min-height: 6;
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact #rule-detail-pane {
            margin-bottom: 0;
            padding: 0 1;
            border: none;
        }
        &.compact .button-row, &.narrow .button-row {
            margin-top: 0;
            grid-size: 2;
            grid-columns: 1fr 1fr;
        }
        &.compact .button-row Button, &.narrow .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
            padding: 0;
            margin: 0;
        }
    }
    """

    def __init__(
        self,
        settings,
        *,
        initial_test_file: str | None = None,
        initial_plan_node_info: Any = None,
    ):
        super().__init__()
        self.settings = settings
        self._root_settings: Any = getattr(settings, "root_settings", settings)
        self._initial_folder_scope: str | None = (
            str(getattr(settings, "folder_path", "") or "").strip() or None
        )
        self._scope_options, self._current_scope_value = self._build_scope_options()
        self._rules_data: list[dict] = []
        self._filtered_rules_data: list[dict] = []
        self._status_filter: str = "all"
        self._search_query: str = ""
        self._mutated: bool = False
        self._test_workspace_items: list[tuple[str, str, str]] = []
        self._selected_test_item: str | None = None
        self._initial_test_file: str | None = (
            str(initial_test_file).strip() if initial_test_file else None
        )
        self._pending_initial_test_file: str | None = self._initial_test_file
        self._initial_test_item_id: str | None = None
        self._initial_plan_node_info: dict[str, Any] | None = (
            dict(initial_plan_node_info)
            if isinstance(initial_plan_node_info, dict)
            else None
        )
        self._last_test_explanation: Any | None = None
        self._winning_rule_identity: tuple[str, Any] | None = None
        self._test_generation: int = 0
        self._discovery_generation: int = 0

    def _build_scope_options(self) -> tuple[list[tuple[str, str]], str]:
        """Build scope selector options for Global Rules, active folder, and saved scopes."""
        from app.core.rule_scopes import normalize_folder_scope_key

        options: list[tuple[str, str]] = [("Global Rules", _GLOBAL_RULE_SCOPE_VALUE)]
        seen_keys: dict[str, str] = {}

        initial_val = _GLOBAL_RULE_SCOPE_VALUE
        if self._initial_folder_scope:
            try:
                canon_initial = normalize_folder_scope_key(self._initial_folder_scope)
            except ValueError:
                canon_initial = self._initial_folder_scope
            seen_keys[canon_initial] = self._initial_folder_scope
            options.append(
                (
                    f"{self._initial_folder_scope} (Active Workspace)",
                    self._initial_folder_scope,
                )
            )
            initial_val = self._initial_folder_scope

        raw_scopes = getattr(self._root_settings, "FOLDER_RULE_SCOPES", None)
        if isinstance(raw_scopes, dict):
            for raw_key in sorted(str(k).strip() for k in raw_scopes if k):
                if not raw_key:
                    continue
                try:
                    canon = normalize_folder_scope_key(raw_key)
                except ValueError:
                    canon = raw_key
                if canon in seen_keys:
                    continue
                seen_keys[canon] = raw_key
                options.append((f"{raw_key} (Folder Scope)", raw_key))

        return options, initial_val

    def _compute_status_counts(self) -> dict[str, int]:
        """Compute counts for All, Active, Disabled, and Masked filter tabs."""
        all_count = len(self._rules_data)
        disabled_count = sum(1 for r in self._rules_data if not r.get("enabled", True))
        masked_count = sum(1 for r in self._rules_data if r.get("masked_by"))
        active_count = sum(
            1
            for r in self._rules_data
            if r.get("enabled", True) and not r.get("masked_by")
        )
        return {
            "all": all_count,
            "active": active_count,
            "disabled": disabled_count,
            "masked": masked_count,
        }

    def _filter_rules_data(self, rules: list[dict]) -> list[dict]:
        """Filter loaded rule rows by the active status tab and search query."""
        status = self._status_filter
        if status == "active":
            filtered = [
                r for r in rules if r.get("enabled", True) and not r.get("masked_by")
            ]
        elif status == "disabled":
            filtered = [r for r in rules if not r.get("enabled", True)]
        elif status == "masked":
            filtered = [r for r in rules if r.get("masked_by")]
        else:
            filtered = list(rules)

        q = self._search_query.strip().lower()
        if q:
            filtered = [
                r
                for r in filtered
                if q in str(r.get("pattern", "")).lower()
                or q in str(r.get("target_folder", "")).lower()
                or q in str(r.get("type", "")).lower()
                or q in str(r.get("action", "")).lower()
                or q in str(r.get("origin", "")).lower()
            ]
        return filtered

    def _update_toolbar_state(self) -> None:
        """Update filter tab labels, active variants, and Enable All Disabled button state."""
        counts = self._compute_status_counts()
        tab_specs = (
            ("all", "#btn-filter-all", f"All ({counts['all']})"),
            ("active", "#btn-filter-active", f"Active ({counts['active']})"),
            ("disabled", "#btn-filter-disabled", f"Disabled ({counts['disabled']})"),
            ("masked", "#btn-filter-masked", f"Masked ({counts['masked']})"),
        )
        for filter_key, btn_id, label in tab_specs:
            with contextlib.suppress(NoMatches):
                btn = self.query_one(btn_id, Button)
                btn.label = label
                btn.variant = (
                    "primary" if self._status_filter == filter_key else "default"
                )
        with contextlib.suppress(NoMatches):
            btn_enable_all = self.query_one("#btn-enable-all-disabled", Button)
            btn_enable_all.label = f"Enable All Disabled ({counts['disabled']})"
            btn_enable_all.disabled = counts["disabled"] == 0

    @staticmethod
    def _ensure_rules_table_columns(table: DataTable) -> None:
        """Configure ActiveRuleManagerModal table columns idempotently."""
        table.cursor_type = "row"
        if not table.columns:
            table.add_columns(
                "Order",
                "Status",
                "Type",
                "Action",
                "Pattern",
                "Target Folder",
                "Precedence",
                "Origin",
            )

    @staticmethod
    def _sample_filename_for_rule(rule: dict[str, Any]) -> str:
        """Choose a representative sample filename for previewing ``rename_pattern``."""
        pattern = str(rule.get("pattern", "") or "").strip()
        if pattern.startswith("*.") and len(pattern) > 2:
            ext = pattern[1:]
            return f"sample_document{ext}"
        if pattern.startswith(".") and " " not in pattern and len(pattern) > 1:
            return f"sample_document{pattern}"
        clean = "".join(
            ch if (ch.isalnum() or ch in ("_", "-", ".")) else "_"
            for ch in pattern.replace("*", "").replace("?", "")
        ).strip("_")
        if clean:
            if "." in clean and not clean.endswith("."):
                return clean
            return f"vendor_{clean}_2026.txt"
        return "sample_document_2026.txt"

    @classmethod
    def _format_rule_detail(
        cls, rule: dict[str, Any] | None
    ) -> tuple[str, str, str, bool]:
        """Format docked detail pane strings ``(step, rename, masking, is_warning)``."""
        if not rule:
            return (
                "Evaluation Step: No rule selected.",
                "",
                "Masking Impact: None",
                False,
            )

        stage = str(rule.get("precedence_stage", "Disabled"))
        prio = rule.get("priority", 0)
        order = rule.get("execution_order")
        active_count = int(rule.get("active_count", 0) or 0)
        if not rule.get("enabled", True) or order is None:
            step_text = "Evaluation Step: Disabled (not evaluated at runtime)"
        elif stage == "Pre-Policy":
            step_text = (
                f"Evaluation Step: #{order} of {active_count} active rules "
                f"(Pre-Learned Policy, Priority {prio} — runs ahead of Learned & Keyword rules)"
            )
        elif stage == "Learned":
            step_text = (
                f"Evaluation Step: #{order} of {active_count} active rules "
                "(Learned Rule, Priority 90 — runs ahead of Post-Learned Policies & Keyword rules)"
            )
        elif stage == "Policy":
            step_text = (
                f"Evaluation Step: #{order} of {active_count} active rules "
                f"(Post-Learned Policy, Priority {prio} — runs ahead of Keyword rules)"
            )
        elif stage == "Extension":
            step_text = (
                f"Evaluation Step: #{order} of {active_count} active rules "
                f"(Extension Rule, Priority {prio} — runs after Keyword rules)"
            )
        else:
            step_text = (
                f"Evaluation Step: #{order} of {active_count} active rules "
                "(Keyword Rule, Priority 80 — runs after Policies)"
            )

        rename_pat = str(rule.get("rename_pattern") or "").strip()
        rename_text = ""
        if rename_pat:
            sample_out = ""
            try:
                import os

                from app.core.pattern_formatter import PatternTokenFormatter

                sample_name = cls._sample_filename_for_rule(rule)
                stem_val, ext_val = os.path.splitext(sample_name)
                target_fld = str(rule.get("target_folder") or "")
                cat_leaf = (
                    target_fld.replace("\\", "/").strip("/").split("/")[-1]
                    if target_fld
                    else "uncategorized"
                )
                sample_out = PatternTokenFormatter.format_pattern(
                    rename_pat,
                    metadata={
                        "date": "2026-01-15",
                        "category": cat_leaf or "uncategorized",
                        "original": stem_val,
                        "stem": stem_val,
                        "extension": ext_val,
                    },
                    seq=1,
                    fallback_original=sample_name,
                )
            except (ValueError, KeyError, TypeError, OSError):
                sample_out = ""
            if sample_out:
                rename_text = (
                    f"Rename Template: {rename_pat}   Sample Output: {sample_out}"
                )
            else:
                rename_text = f"Rename Template: {rename_pat}"

        masked_by = rule.get("masked_by")
        shadows = rule.get("shadows") or []
        if masked_by:
            mask_text = (
                f"Masking Impact: Masked by higher-precedence rule '{masked_by}'"
            )
            is_warning = True
        elif shadows:
            first = shadows[0]
            first_stage = first.get("precedence_stage", first.get("kind", "rule"))
            first_pat = first.get("pattern", "")
            first_tgt = first.get("target_folder") or "(none)"
            extra = f" (+{len(shadows) - 1} more)" if len(shadows) > 1 else ""
            mask_text = (
                f"Masking Impact: Shadows active {first_stage} rule "
                f"'{first_pat}' -> {first_tgt}{extra}"
            )
            is_warning = True
        else:
            mask_text = "Masking Impact: None"
            is_warning = False

        return step_text, rename_text, mask_text, is_warning

    def _update_detail_pane(self, rule: dict[str, Any] | None) -> None:
        """Refresh the docked Selected Rule Details pane for ``rule``."""
        step_text, rename_text, mask_text, is_warning = self._format_rule_detail(rule)
        try:
            self.query_one("#rule-detail-step", Static).update(step_text)
            rename_widget = self.query_one("#rule-detail-rename", Static)
            rename_widget.update(rename_text)
            rename_widget.display = bool(rename_text)
            mask_widget = self.query_one("#rule-detail-masking", Static)
            mask_widget.update(mask_text)
            mask_widget.set_class(is_warning, "detail-warning")
        except NoMatches:
            pass

    def _populate_rules_table(
        self, table: DataTable, prev_cursor: int = 0, reload: bool = True
    ) -> None:
        """Populate rules table rows in runtime evaluation order using active filters."""
        self._ensure_rules_table_columns(table)
        if reload:
            self._rules_data = self._load_rules_data()
        self._filtered_rules_data = self._filter_rules_data(self._rules_data)
        table.clear()
        for idx, r in enumerate(self._filtered_rules_data):
            is_winner = self._row_matches_winner(r)
            order_disp = (
                str(r["execution_order"])
                if r.get("execution_order") is not None
                else "—"
            )
            if is_winner:
                from rich.text import Text

                order_disp_cell: Any = Text(f"★ {order_disp}", style="bold green")
            else:
                order_disp_cell = order_disp
            target_disp: Any = r["target_folder"]
            if r.get("rename_pattern"):
                from rich.text import Text

                raw_target = r["target_folder"]
                target_disp = Text(
                    f"{raw_target} [rename]" if raw_target else "[rename]"
                )
            table.add_row(
                order_disp_cell,
                r["status"],
                r["type"],
                r.get("action", "move"),
                r["pattern"],
                target_disp,
                r["precedence_label"],
                r.get("origin", "Global"),
                key=f"rule_row_{idx}",
            )
        selected_rule: dict[str, Any] | None = None
        if self._filtered_rules_data:
            target_row = max(0, min(prev_cursor, len(self._filtered_rules_data) - 1))
            table.move_cursor(row=target_row)
            selected_rule = self._filtered_rules_data[target_row]
        self._update_detail_pane(selected_rule)

    def compose(self) -> ComposeResult:
        """Compose active rule manager children."""
        self._rules_data = self._load_rules_data()
        counts = self._compute_status_counts()
        with ModalBox(classes="rule-manager-box modal-box"):
            yield Heading(
                "Active Rule Manager",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Vertical(classes="modal-body"):
                with Horizontal(classes="rule-scope-row", id="rule-scope-row"):
                    yield Label("Target Scope:", id="lbl-rule-scope")
                    scope_sel = Select(
                        self._scope_options,
                        value=self._current_scope_value,
                        allow_blank=False,
                        id="select-rule-scope",
                    )
                    scope_sel.tooltip = "Switch between Global Rules, the active workspace folder, and saved folder scopes"
                    yield scope_sel
                with Horizontal(classes="rule-toolbar", id="rule-toolbar"):
                    with Horizontal(
                        classes="status-filter-tabs", id="status-filter-tabs"
                    ):
                        btn_all = Button(
                            f"All ({counts['all']})",
                            id="btn-filter-all",
                            variant="primary"
                            if self._status_filter == "all"
                            else "default",
                        )
                        btn_all.tooltip = "Show all rules"
                        yield btn_all
                        btn_active = Button(
                            f"Active ({counts['active']})",
                            id="btn-filter-active",
                            variant="primary"
                            if self._status_filter == "active"
                            else "default",
                        )
                        btn_active.tooltip = "Show only active rules"
                        yield btn_active
                        btn_disabled = Button(
                            f"Disabled ({counts['disabled']})",
                            id="btn-filter-disabled",
                            variant="primary"
                            if self._status_filter == "disabled"
                            else "default",
                        )
                        btn_disabled.tooltip = "Show only disabled or staged rules"
                        yield btn_disabled
                        btn_masked = Button(
                            f"Masked ({counts['masked']})",
                            id="btn-filter-masked",
                            variant="primary"
                            if self._status_filter == "masked"
                            else "default",
                        )
                        btn_masked.tooltip = (
                            "Show only rules masked by higher-priority rules"
                        )
                        yield btn_masked
                    btn_enable_all = Button(
                        f"Enable All Disabled ({counts['disabled']})",
                        id="btn-enable-all-disabled",
                        variant="primary",
                        disabled=(counts["disabled"] == 0),
                    )
                    btn_enable_all.tooltip = "Enable all disabled keywords, learned rules, policies, and extensions"
                    yield btn_enable_all
                inp_filter = Input(
                    placeholder="Filter pattern or target folder...",
                    id="inp-rule-filter",
                )
                inp_filter.tooltip = "Filter rules by pattern, target folder, or type"
                yield inp_filter
                with Horizontal(classes="rule-test-bar", id="rule-test-bar"):
                    yield Label("Test File:", id="lbl-rule-test-file")
                    test_sel = Select(
                        [],
                        allow_blank=True,
                        prompt="Test workspace file against rules...",
                        id="select-test-file",
                        disabled=True,
                    )
                    test_sel.tooltip = (
                        "Run offline five-tier rule explanation on a workspace file"
                    )
                    yield test_sel
                table = DataTable(id="rules-table")
                self._populate_rules_table(table, reload=False)
                yield table
                initial_rule = (
                    self._filtered_rules_data[0] if self._filtered_rules_data else None
                )
                step_text, rename_text, mask_text, is_warning = (
                    self._format_rule_detail(initial_rule)
                )
                with Vertical(id="rule-detail-pane"):
                    yield Label("# Selected Rule Details", id="lbl-rule-detail-title")
                    yield Static(step_text, id="rule-detail-step")
                    rename_widget = Static(rename_text, id="rule-detail-rename")
                    rename_widget.display = bool(rename_text)
                    yield rename_widget
                    mask_widget = Static(mask_text, id="rule-detail-masking")
                    if is_warning:
                        mask_widget.add_class("detail-warning")
                    yield mask_widget
                    trace_widget = Static("", id="rule-detail-trace")
                    trace_widget.display = False
                    yield trace_widget
            with Vertical(classes="modal-footer"):
                with Horizontal(classes="button-row"):
                    btn_toggle = Button(
                        "Toggle Status", id="btn-toggle-rule", variant="default"
                    )
                    btn_toggle.tooltip = (
                        "Toggle active/disabled status of selected rule"
                    )
                    yield btn_toggle
                    btn_delete = Button(
                        "Delete Rule", id="btn-delete-rule", variant="error"
                    )
                    btn_delete.tooltip = "Delete selected rule after confirmation"
                    yield btn_delete
                    btn_edit = Button(
                        "Edit Rule", id="btn-edit-rule", variant="default"
                    )
                    btn_edit.tooltip = (
                        "Edit pattern or destination folder of selected rule"
                    )
                    yield btn_edit
                    btn_add = Button("Add Rule", id="btn-add-rule", variant="primary")
                    btn_add.tooltip = "Add a new keyword rule or policy"
                    yield btn_add

                with Horizontal(classes="button-row"):
                    btn_close = Button("Close", id="btn-close-rules", variant="default")
                    btn_close.tooltip = "Close active rule manager"
                    yield btn_close
                    btn_import = Button(
                        "Import Rules", id="btn-import-rules", variant="default"
                    )
                    btn_import.tooltip = "Import rules from Hazel, DropIt, or TagSpaces"
                    yield btn_import
                    btn_export = Button(
                        "Export Rules", id="btn-export-rules", variant="default"
                    )
                    btn_export.tooltip = (
                        "Export active rules to Sortify JSON, Hazel, or DropIt"
                    )
                    yield btn_export
                    btn_browse = Button(
                        "Browse Templates",
                        id="btn-browse-templates",
                        variant="primary",
                    )
                    btn_browse.tooltip = "Browse and apply starter rule templates"
                    yield btn_browse

    def on_mount(self) -> None:
        """Set up columns and load rules on mount."""
        super().on_mount()
        try:
            table = self.query_one("#rules-table", DataTable)
        except NoMatches:
            return
        if not table.columns:
            self._populate_rules_table(table)
        self._update_toolbar_state()
        if self.focused is None:
            table.focus()
        self._update_detail_pane(self._get_selected_rule())
        masked_rows = [r for r in self._rules_data if r.get("masked_by")]
        if masked_rows:
            self.announce(
                f"Opened active rule manager. Warning: {len(masked_rows)} rule(s) masked by higher-precedence rules."
            )
        else:
            self.announce("Opened active rule manager.")
        self._start_test_file_discovery()

    def on_unmount(self) -> None:
        """Cancel any in-flight file test or workspace discovery workers on unmount."""
        self._cancel_pending_file_test()
        self._cancel_pending_test_discovery()

    def _cancel_pending_file_test(self) -> int:
        """Cancel any in-flight file test worker and advance the test generation counter."""
        self._test_generation += 1
        with contextlib.suppress(
            ScreenStackError, RuntimeError, LookupError, AttributeError
        ):
            self.workers.cancel_group(self, "arm-file-test")
        return self._test_generation

    def _cancel_pending_test_discovery(self) -> int:
        """Cancel any in-flight workspace discovery worker and advance the discovery generation counter."""
        self._discovery_generation += 1
        with contextlib.suppress(
            ScreenStackError, RuntimeError, LookupError, AttributeError
        ):
            self.workers.cancel_group(self, "arm-workspace-discovery")
        return self._discovery_generation

    def _row_matches_winner(self, row: dict[str, Any]) -> bool:
        """Return True if ``row`` matches the winning rule from the active file test."""
        if self._winning_rule_identity is None:
            return False
        if not row.get("enabled", True):
            return False
        win_kind, win_key = self._winning_rule_identity
        if row.get("kind") != win_kind:
            return False
        if win_kind == "policy":
            return row.get("policy_idx") == win_key
        return row.get("original_key") == win_key

    def _start_test_file_discovery(self) -> None:
        """Start background discovery of workspace files for `#select-test-file`."""
        generation = self._cancel_pending_test_discovery()
        eff_base, eff_sources = self._resolve_preview_workspace()
        self._discover_test_files_worker(
            self.settings, eff_base, eff_sources, generation
        )

    @work(thread=True, exclusive=True, group="arm-workspace-discovery")
    def _discover_test_files_worker(
        self,
        eff_settings: Any,
        eff_base: str | None,
        eff_sources: list[str] | None,
        generation: int,
    ) -> None:
        """Discover workspace files off the UI thread for the ActiveRuleManagerModal tester."""
        import os

        from app.core.scanner import (
            get_files_from_sources,
            get_files_recursively,
            parse_item_identifier,
        )

        worker = get_current_worker()
        if worker.is_cancelled or generation != self._discovery_generation:
            return
        raw_items: list[str] = []
        if eff_sources and isinstance(eff_sources, list):
            valid_sources = [s for s in eff_sources if s and os.path.isdir(str(s))]
            if valid_sources:
                raw_items = get_files_from_sources(valid_sources, settings=eff_settings)
        if not raw_items and eff_base and os.path.isdir(str(eff_base)):
            raw_items = get_files_recursively(str(eff_base), settings=eff_settings)

        discovered: list[tuple[str, str, str]] = []
        for item in raw_items[: RuleEditModal.MAX_WORKSPACE_PREVIEW_FILES]:
            s_root, rel_p = parse_item_identifier(
                item, default_base_dir=str(eff_base or "")
            )
            discovered.append((item, s_root, rel_p))
        if worker.is_cancelled or generation != self._discovery_generation:
            return
        self.dispatch_to_ui(self._apply_discovered_test_files, discovered, generation)

    def _apply_discovered_test_files(
        self,
        discovered: list[tuple[str, str, str]],
        generation: int | None = None,
    ) -> None:
        """Populate `#select-test-file` on the UI thread."""
        if not self.is_attached or (
            generation is not None and generation != self._discovery_generation
        ):
            return
        items = list(discovered)
        matched_item_id: str | None = None
        pending_file = self._pending_initial_test_file
        if pending_file:
            import os

            from app.core.scanner import parse_item_identifier

            eff_base, _ = self._resolve_preview_workspace()
            p_root, p_rel = parse_item_identifier(
                pending_file, default_base_dir=str(eff_base or "")
            )
            norm_pending = pending_file.replace("\\", "/")
            norm_p_rel = p_rel.replace("\\", "/")
            p_abs = (
                os.path.normcase(os.path.abspath(os.path.join(p_root, p_rel)))
                if p_root
                else os.path.normcase(os.path.abspath(p_rel))
            )
            for item_id, s_root, rel_p in items:
                norm_id = item_id.replace("\\", "/")
                norm_rel = rel_p.replace("\\", "/")
                cand_abs = (
                    os.path.normcase(os.path.abspath(os.path.join(s_root, rel_p)))
                    if s_root
                    else os.path.normcase(os.path.abspath(rel_p))
                )
                if (
                    norm_id == norm_pending
                    or norm_rel == norm_p_rel
                    or norm_rel == norm_pending
                    or cand_abs == p_abs
                ):
                    matched_item_id = item_id
                    break
            if matched_item_id is None:
                matched_item_id = pending_file
                items.insert(0, (matched_item_id, p_root, p_rel))
            self._initial_test_item_id = matched_item_id
            self._pending_initial_test_file = None

        self._test_workspace_items = items
        with contextlib.suppress(NoMatches):
            sel = self.query_one("#select-test-file", Select)
            options = [(rel_p, item_id) for item_id, _s, rel_p in items]
            with sel.prevent(Select.Changed):
                sel.set_options(options)
                if matched_item_id is not None:
                    sel.value = matched_item_id
            sel.disabled = not bool(options)

        if matched_item_id is not None:
            self._selected_test_item = matched_item_id
            self._start_selected_file_test(jump_to_winner=True)

    @staticmethod
    def _format_explanation_trace_text(exp: Any) -> str:
        """Format a ``FileRoutingExplanation`` for display in `#rule-detail-trace`."""
        from app.ui.markup_utils import (
            format_clustering_backend_label,
            format_routing_source_label,
        )

        lines: list[str] = []
        non_rule = getattr(exp, "non_rule_summary", None)
        if exp.matched and exp.winning_rule is not None:
            winner = exp.winning_rule
            dest = winner.target_path or "(no folder move)"
            act_part = f" | action: {winner.action}" if winner.action else ""
            lines.append(
                f"File Test Winner: [{winner.tier}] '{winner.rule_label}' -> {dest}{act_part}"
            )
            if exp.clauses:
                clause_parts: list[str] = []
                for cl in exp.clauses[:6]:
                    badge = "✓" if cl.matched else "✗"
                    neg = "NOT " if cl.negate else ""
                    clause_parts.append(
                        f"{badge} {neg}{cl.field} {cl.operator} '{cl.expected}' (obs: {cl.observed})"
                    )
                extra_cl = (
                    f" (+{len(exp.clauses) - 6} more)" if len(exp.clauses) > 6 else ""
                )
                lines.append(f"Clauses: {'; '.join(clause_parts)}{extra_cl}")
        elif exp.halted:
            lines.append(f"File Test Result: Halted by '{exp.halted_by}' (no winner)")
        elif non_rule is not None:
            routed_by = getattr(non_rule, "routed_by", None)
            route_lbl = (
                format_routing_source_label(routed_by)
                if routed_by
                else "Non-Rule Placement"
            )
            lines.append(
                f"File Test Result: No active rule matched (routed by {route_lbl})."
            )
            cluster_kw = getattr(non_rule, "cluster_keywords", None)
            if cluster_kw:
                lines.append(f"Cluster Keywords: {cluster_kw}")
            else:
                match_val = getattr(non_rule, "match", None)
                if match_val:
                    lines.append(f"Placement Detail: {match_val}")
            backend = getattr(non_rule, "clustering_backend", None)
            if backend:
                lines.append(
                    f"Clustering Mode: {format_clustering_backend_label(backend)}"
                )
            fallback_reason = getattr(non_rule, "fallback_reason", None)
            if fallback_reason:
                lines.append(f"Fallback Reason: {fallback_reason}")
            ambiguity_reason = getattr(non_rule, "ambiguity_reason", None)
            if ambiguity_reason:
                lines.append(f"Review Reason: {ambiguity_reason}")
            suggested_folder = getattr(non_rule, "suggested_folder", None)
            if suggested_folder:
                lines.append(f"Suggested Folder: {suggested_folder}")
        else:
            lines.append("File Test Result: No active rule matched.")

        if exp.shadowed_matches:
            first_s = exp.shadowed_matches[0]
            s_dest = first_s.target_path or first_s.action or "(none)"
            extra_s = (
                f" (+{len(exp.shadowed_matches) - 1} more)"
                if len(exp.shadowed_matches) > 1
                else ""
            )
            lines.append(
                f"Shadowed: [{first_s.tier}] '{first_s.rule_label}' -> {s_dest}{extra_s}"
            )
        return "\n".join(lines)

    def _start_selected_file_test(self, *, jump_to_winner: bool) -> None:
        """Start background routing explanation for ``_selected_test_item``."""
        item_id = self._selected_test_item
        if not item_id:
            return
        selected_tuple = next(
            (
                (s_root, rel_p)
                for iid, s_root, rel_p in self._test_workspace_items
                if iid == item_id
            ),
            None,
        )
        if selected_tuple is None:
            return
        s_root, rel_p = selected_tuple
        active_app: Any = None
        with contextlib.suppress(ScreenStackError, AttributeError):
            active_app = self.app
        eff_db = getattr(active_app, "db", None)
        eff_base, _eff_sources = self._resolve_preview_workspace()
        generation = self._cancel_pending_file_test()
        plan_node_info = (
            self._initial_plan_node_info
            if item_id == self._initial_test_item_id
            else None
        )
        self._run_file_test_worker(
            item_id,
            s_root,
            rel_p,
            self.settings,
            eff_db,
            eff_base,
            generation,
            jump_to_winner=jump_to_winner,
            plan_node_info=plan_node_info,
        )

    def _on_rules_mutated(self, *, preserve_focus: bool = True) -> None:
        """Clear stale winner state, refresh the table, and re-run any active file test."""
        self._mutated = True
        self._cancel_pending_file_test()
        self._winning_rule_identity = None
        self._last_test_explanation = None
        self._refresh_table(preserve_focus=preserve_focus)
        if self._selected_test_item is not None:
            self._start_selected_file_test(jump_to_winner=False)

    @on(Select.Changed, "#select-test-file")
    def on_test_file_changed(self, event: Select.Changed) -> None:
        """Run offline five-tier routing explanation when a test file is selected."""
        if _is_select_blank(event.value):
            self._cancel_pending_file_test()
            self._selected_test_item = None
            self._last_test_explanation = None
            self._winning_rule_identity = None
            with contextlib.suppress(NoMatches):
                trace_w = self.query_one("#rule-detail-trace", Static)
                trace_w.update("")
                trace_w.display = False
            self._refresh_table(preserve_focus=False, reload=False)
            return

        self._selected_test_item = str(event.value)
        self._start_selected_file_test(jump_to_winner=True)

    @work(thread=True, exclusive=True, group="arm-file-test")
    def _run_file_test_worker(
        self,
        item_id: str,
        s_root: str,
        rel_p: str,
        eff_settings: Any,
        eff_db: Any,
        eff_base: str | None,
        generation: int,
        *,
        jump_to_winner: bool = True,
        plan_node_info: dict[str, Any] | None = None,
    ) -> None:
        """Run ``explain_file_routing`` off the UI thread for the selected test file."""
        import os

        from app.core.metadata import explain_file_routing

        worker = get_current_worker()
        if worker.is_cancelled or generation != self._test_generation:
            return
        abs_p = (
            os.path.abspath(os.path.join(s_root, rel_p))
            if s_root
            else os.path.abspath(rel_p)
        )
        exp = explain_file_routing(
            rel_p,
            eff_settings,
            abs_file_path=abs_p,
            db=eff_db,
            base_dir=s_root or eff_base,
            plan_node_info=plan_node_info,
        )
        if worker.is_cancelled or generation != self._test_generation:
            return
        self.dispatch_to_ui(
            self._apply_file_test_result, item_id, exp, generation, jump_to_winner
        )

    def _apply_file_test_result(
        self,
        item_id: str,
        exp: Any,
        generation: int | None = None,
        jump_to_winner: bool = True,
    ) -> None:
        """Highlight the winning rule row in `#rules-table` and display trace in `#rule-detail-pane`."""
        from rich.text import Text

        if (
            not self.is_attached
            or (generation is not None and generation != self._test_generation)
            or item_id != self._selected_test_item
        ):
            return
        self._last_test_explanation = exp
        if exp.matched and exp.winning_rule is not None:
            w = exp.winning_rule
            if w.rule_kind == "policy":
                self._winning_rule_identity = ("policy", w.policy_index)
            else:
                self._winning_rule_identity = (w.rule_kind, w.rule_key)
        else:
            self._winning_rule_identity = None

        # Refresh table to show winner star and optionally jump cursor to winning row
        try:
            table = self.query_one("#rules-table", DataTable)
            prev_cursor = table.cursor_row if table.row_count > 0 else 0
            self._populate_rules_table(table, prev_cursor=prev_cursor, reload=False)
            winner_row_idx: int | None = None
            for idx, r in enumerate(self._filtered_rules_data):
                if self._row_matches_winner(r):
                    winner_row_idx = idx
                    break
            if jump_to_winner and winner_row_idx is not None:
                table.move_cursor(row=winner_row_idx)
                self._update_detail_pane(self._filtered_rules_data[winner_row_idx])
            else:
                self._update_detail_pane(self._get_selected_rule())
        except NoMatches:
            pass

        trace_text = self._format_explanation_trace_text(exp)
        with contextlib.suppress(NoMatches):
            trace_w = self.query_one("#rule-detail-trace", Static)
            trace_w.update(Text(trace_text))
            trace_w.display = True
        self.announce(
            trace_text.splitlines()[0] if trace_text else "File test complete."
        )

    def _load_rules_data(self) -> list[dict]:
        """Aggregate active and disabled rules in exact runtime evaluation order with masking details."""
        from app.core.policy_engine import (
            compute_active_rule_masking_details,
            is_pre_learned_policy,
        )
        from app.core.rule_scopes import classify_rule_origin

        def _origin_label(
            kind: str, *, key: str | None = None, policy: Any | None = None
        ) -> str:
            return classify_rule_origin(
                self.settings, kind, key=key, policy=policy
            ).capitalize()

        masked_map, shadows_map = compute_active_rule_masking_details(self.settings)

        active_pre_policies: list[tuple[int, int, dict[str, Any]]] = []
        active_learned: list[dict[str, Any]] = []
        active_post_policies: list[tuple[int, int, dict[str, Any]]] = []
        active_keyword: list[dict[str, Any]] = []
        disabled_rules: list[dict[str, Any]] = []

        policies = getattr(self.settings, "POLICIES", []) or []
        for idx, pol in enumerate(policies):
            if not isinstance(pol, dict):
                continue
            is_enabled = pol.get("enabled", True) is not False
            prio = int(pol.get("priority", 0) or 0)
            pre_learned = is_pre_learned_policy(pol)
            masker = masked_map.get(("policy", idx)) if is_enabled else None
            if not is_enabled:
                status_str = "Disabled"
            elif masker is not None:
                status_str = f"⚠ Masked by '{masker}'"
            else:
                status_str = "Active"
            pol_type_raw = str(pol.get("type", "policy"))
            raw_action = str(pol.get("action") or "").strip()
            display_action = raw_action or (
                "unarchive"
                if pol_type_raw.lower() == "unarchive"
                else (
                    "trash"
                    if pol_type_raw.lower() == "duplicate"
                    and not str(pol.get("target_path", ""))
                    else "move"
                )
            )
            stage = (
                ("Pre-Policy" if pre_learned else "Policy")
                if is_enabled
                else "Disabled"
            )
            prec_label = f"{stage} ({prio})" if is_enabled else "Disabled"
            entry: dict[str, Any] = {
                "kind": "policy",
                "status": status_str,
                "origin": _origin_label("policy", policy=pol),
                "enabled": is_enabled,
                "masked_by": masker,
                "shadows": [],
                "type": _format_policy_type_badge(pol),
                "pattern": str(pol.get("expression", "")),
                "target_folder": str(pol.get("target_path", "")),
                "rename_pattern": str(pol.get("rename_pattern", "") or ""),
                "priority": prio,
                "precedence_stage": stage,
                "precedence_label": prec_label,
                "halting": bool(pol.get("halting", False)),
                "action": display_action,
                "policy_idx": idx,
                "original": pol,
            }
            if not is_enabled:
                disabled_rules.append(entry)
            elif pre_learned:
                active_pre_policies.append((-prio, idx, entry))
            else:
                active_post_policies.append((-prio, idx, entry))

        learned_rules = getattr(self.settings, "LEARNED_RULES", {}) or {}
        for kw, target in learned_rules.items():
            masker = masked_map.get(("learned", kw))
            status_str = f"⚠ Masked by '{masker}'" if masker is not None else "Active"
            active_learned.append(
                {
                    "kind": "learned",
                    "status": status_str,
                    "origin": _origin_label("learned", key=kw),
                    "enabled": True,
                    "masked_by": masker,
                    "shadows": [],
                    "type": "learned",
                    "action": "move",
                    "pattern": str(kw),
                    "target_folder": str(target),
                    "rename_pattern": "",
                    "priority": 90,
                    "precedence_stage": "Learned",
                    "precedence_label": "Learned",
                    "original_key": kw,
                }
            )

        kw_rules = getattr(self.settings, "KEYWORD_RULES", {}) or {}
        for kw, target in kw_rules.items():
            masker = masked_map.get(("keyword", kw))
            status_str = f"⚠ Masked by '{masker}'" if masker is not None else "Active"
            active_keyword.append(
                {
                    "kind": "keyword",
                    "status": status_str,
                    "origin": _origin_label("keyword", key=kw),
                    "enabled": True,
                    "masked_by": masker,
                    "shadows": [],
                    "type": "keyword",
                    "action": "move",
                    "pattern": str(kw),
                    "target_folder": str(target),
                    "rename_pattern": "",
                    "priority": 80,
                    "precedence_stage": "Keyword",
                    "precedence_label": "Keyword",
                    "original_key": kw,
                }
            )

        dis_learned_rules = getattr(self.settings, "DISABLED_LEARNED_RULES", {}) or {}
        for kw, target in sorted(dis_learned_rules.items()):
            disabled_rules.append(
                {
                    "kind": "learned",
                    "status": "Disabled",
                    "origin": _origin_label("learned", key=kw),
                    "enabled": False,
                    "masked_by": None,
                    "shadows": [],
                    "type": "learned",
                    "action": "move",
                    "pattern": str(kw),
                    "target_folder": str(target),
                    "rename_pattern": "",
                    "priority": 90,
                    "precedence_stage": "Disabled",
                    "precedence_label": "Disabled",
                    "original_key": kw,
                }
            )

        dis_rules = getattr(self.settings, "DISABLED_KEYWORD_RULES", {}) or {}
        for kw, target in sorted(dis_rules.items()):
            disabled_rules.append(
                {
                    "kind": "keyword",
                    "status": "Disabled",
                    "origin": _origin_label("keyword", key=kw),
                    "enabled": False,
                    "masked_by": None,
                    "shadows": [],
                    "type": "keyword",
                    "action": "move",
                    "pattern": str(kw),
                    "target_folder": str(target),
                    "rename_pattern": "",
                    "priority": 80,
                    "precedence_stage": "Disabled",
                    "precedence_label": "Disabled",
                    "original_key": kw,
                }
            )

        active_extension: list[dict[str, Any]] = []

        def _append_extension_rows(
            ext_map: dict[str, Any], *, is_enabled: bool
        ) -> None:
            status_label = "Active" if is_enabled else "Disabled"
            stage_label = "Extension" if is_enabled else "Disabled"
            target_list = active_extension if is_enabled else disabled_rules
            for ext_key, ext_val in sorted(ext_map.items()):
                if isinstance(ext_val, (list, tuple, set)):
                    pattern_str = ", ".join(str(e) for e in ext_val)
                    target_str = str(ext_key)
                    ext_shape = "category"
                elif isinstance(ext_val, str):
                    pattern_str = str(ext_key)
                    target_str = str(ext_val)
                    ext_shape = "flat"
                else:
                    continue
                target_list.append(
                    {
                        "kind": "extension",
                        "status": status_label,
                        "origin": _origin_label("extension", key=ext_key),
                        "enabled": is_enabled,
                        "masked_by": None,
                        "shadows": [],
                        "type": "Extension",
                        "action": "map",
                        "pattern": pattern_str,
                        "target_folder": target_str,
                        "rename_pattern": "",
                        "priority": 50,
                        "precedence_stage": stage_label,
                        "precedence_label": stage_label,
                        "original_key": ext_key,
                        "original_value": ext_val,
                        "ext_shape": ext_shape,
                    }
                )

        _append_extension_rows(
            getattr(self.settings, "EXTENSION_CATEGORIES", {}) or {},
            is_enabled=True,
        )
        _append_extension_rows(
            getattr(self.settings, "DISABLED_EXTENSION_CATEGORIES", {}) or {},
            is_enabled=False,
        )

        active_pre_policies.sort(key=lambda item: (item[0], item[1]))
        active_post_policies.sort(key=lambda item: (item[0], item[1]))

        ordered_active: list[dict[str, Any]] = [
            *(entry for _, _, entry in active_pre_policies),
            *active_learned,
            *(entry for _, _, entry in active_post_policies),
            *active_keyword,
            *active_extension,
        ]

        active_rows_by_id: dict[tuple[str, Any], dict[str, Any]] = {}
        active_total = len(ordered_active)
        for pos, row in enumerate(ordered_active):
            row["execution_order"] = pos + 1
            row["active_count"] = active_total
            kind = row["kind"]
            if kind == "policy":
                active_rows_by_id[("policy", row["policy_idx"])] = row
            elif kind in ("learned", "keyword"):
                active_rows_by_id[(kind, row["original_key"])] = row

        for high_id, shadowed_ids in shadows_map.items():
            high_row = active_rows_by_id.get(high_id)
            if high_row is None:
                continue
            high_shadows = high_row["shadows"]
            for low_id in shadowed_ids:
                low_row = active_rows_by_id.get(low_id)
                if low_row is None:
                    continue
                high_shadows.append(
                    {
                        "kind": low_row["kind"],
                        "precedence_stage": low_row["precedence_stage"],
                        "pattern": low_row["pattern"],
                        "target_folder": low_row["target_folder"],
                    }
                )

        for row in disabled_rules:
            row["execution_order"] = None
            row["active_count"] = active_total

        return [*ordered_active, *disabled_rules]

    def _refresh_table(self, preserve_focus: bool = True, reload: bool = True) -> None:
        """Re-populate rules table while preserving cursor and focus."""
        table = self.query_one("#rules-table", DataTable)
        focused = self.focused
        had_table_focus = focused is table
        prev_cursor = table.cursor_row if table.row_count > 0 else 0

        self._populate_rules_table(table, prev_cursor=prev_cursor, reload=reload)
        self._update_toolbar_state()

        if preserve_focus:
            if had_table_focus:
                table.focus()
            elif focused and getattr(focused, "id", None):
                try:
                    self.query_one(f"#{focused.id}").focus()
                except _UI_QUERY_ERRORS:
                    table.focus()

    def _get_selected_rule(self) -> dict | None:
        """Return the currently highlighted rule dictionary."""
        table = self.query_one("#rules-table", DataTable)
        if not self._filtered_rules_data or table.row_count == 0:
            return None
        row_idx = table.cursor_row
        if 0 <= row_idx < len(self._filtered_rules_data):
            return self._filtered_rules_data[row_idx]
        return None

    def _set_status_filter(self, status_filter: str) -> None:
        """Switch active status filter tab and refresh displayed rows."""
        self._status_filter = status_filter
        self._refresh_table(preserve_focus=False, reload=False)
        self.announce(
            f"Filtered rules by {status_filter}: showing {len(self._filtered_rules_data)} rule(s)."
        )

    @on(Select.Changed, "#select-rule-scope")
    def on_scope_changed(self, event: Select.Changed) -> None:
        """Switch active rule scope view and reload table, status counts, and detail pane."""
        if _is_select_blank(event.value):
            return
        new_scope = str(event.value)
        if new_scope == self._current_scope_value:
            return
        self._apply_scope_selection(new_scope)

    def _apply_scope_selection(self, scope_value: str) -> None:
        """Switch ``self.settings`` to the requested scope and reload UI state."""
        from app.core.rule_scopes import ScopedSettingsView, resolve_scoped_settings

        self._cancel_pending_file_test()
        self._cancel_pending_test_discovery()
        self._test_workspace_items = []
        self._selected_test_item = None
        self._last_test_explanation = None
        self._winning_rule_identity = None
        with contextlib.suppress(NoMatches):
            trace_w = self.query_one("#rule-detail-trace", Static)
            trace_w.update("")
            trace_w.display = False
        with contextlib.suppress(NoMatches):
            sel_test = self.query_one("#select-test-file", Select)
            with sel_test.prevent(Select.Changed):
                sel_test.set_options([])
                sel_test.clear()
            sel_test.disabled = True

        if scope_value == _GLOBAL_RULE_SCOPE_VALUE:
            if isinstance(self.settings, ScopedSettingsView):
                self.settings = self.settings.for_folder(None)
            else:
                self.settings = self._root_settings
            self._current_scope_value = _GLOBAL_RULE_SCOPE_VALUE
            self._refresh_table(preserve_focus=True)
            self._start_test_file_discovery()
            self.announce("Switched rule scope to Global Rules.")
            return

        if isinstance(self.settings, ScopedSettingsView):
            self.settings = self.settings.for_folder(scope_value)
        else:
            self.settings = resolve_scoped_settings(self._root_settings, scope_value)
        self._current_scope_value = scope_value
        self._refresh_table(preserve_focus=True)
        self._start_test_file_discovery()
        self.announce(f"Switched rule scope to folder: {scope_value}.")

    def _resolve_preview_workspace(self) -> tuple[str | None, list[str] | None]:
        """Return ``(base_dir, source_dirs)`` for rule match previews matching the active Target Scope."""
        scope_val = getattr(self, "_current_scope_value", _GLOBAL_RULE_SCOPE_VALUE)
        if (
            isinstance(scope_val, str)
            and scope_val.strip()
            and scope_val != _GLOBAL_RULE_SCOPE_VALUE
        ):
            return scope_val, [scope_val]
        active_app: Any = None
        with contextlib.suppress(ScreenStackError, AttributeError):
            active_app = self.app
        return getattr(active_app, "base_dir", None), getattr(
            active_app, "source_dirs", None
        )

    @on(Button.Pressed, "#btn-filter-all")
    def action_filter_all(self) -> None:
        """Show all rules."""
        self._set_status_filter("all")

    @on(Button.Pressed, "#btn-filter-active")
    def action_filter_active(self) -> None:
        """Show only active rules."""
        self._set_status_filter("active")

    @on(Button.Pressed, "#btn-filter-disabled")
    def action_filter_disabled(self) -> None:
        """Show only disabled rules."""
        self._set_status_filter("disabled")

    @on(Button.Pressed, "#btn-filter-masked")
    def action_filter_masked(self) -> None:
        """Show only masked rules."""
        self._set_status_filter("masked")

    @on(Input.Changed, "#inp-rule-filter")
    def on_rule_filter_changed(self, event: Input.Changed) -> None:
        """Filter displayed rules as the user types in the search box."""
        self._search_query = str(event.value or "")
        self._refresh_table(preserve_focus=True, reload=False)

    @on(Button.Pressed, "#btn-enable-all-disabled")
    def action_enable_all_disabled(self) -> None:
        """Enable all disabled keywords, learned rules, policies, and extensions in one action."""
        enabled_count = 0

        dis_kw = dict(getattr(self.settings, "DISABLED_KEYWORD_RULES", {}) or {})
        if dis_kw:
            kw_rules = dict(getattr(self.settings, "KEYWORD_RULES", {}) or {})
            for kw, tgt in dis_kw.items():
                kw_rules[kw] = tgt
                enabled_count += 1
            self.settings.KEYWORD_RULES = kw_rules
            self.settings.DISABLED_KEYWORD_RULES = {}

        dis_learned = dict(getattr(self.settings, "DISABLED_LEARNED_RULES", {}) or {})
        if dis_learned:
            learned_rules = dict(getattr(self.settings, "LEARNED_RULES", {}) or {})
            for kw, tgt in dis_learned.items():
                learned_rules[kw] = tgt
                enabled_count += 1
            self.settings.LEARNED_RULES = learned_rules
            self.settings.DISABLED_LEARNED_RULES = {}

        dis_ext = copy.deepcopy(
            dict(getattr(self.settings, "DISABLED_EXTENSION_CATEGORIES", {}) or {})
        )
        if dis_ext:
            ext_cats = copy.deepcopy(
                dict(getattr(self.settings, "EXTENSION_CATEGORIES", {}) or {})
            )
            for ext_key, ext_val in dis_ext.items():
                if (
                    ext_key in ext_cats
                    and isinstance(ext_cats[ext_key], list)
                    and isinstance(ext_val, list)
                ):
                    merged = list(ext_cats[ext_key])
                    for item in ext_val:
                        if item not in merged:
                            merged.append(item)
                    ext_cats[ext_key] = merged
                else:
                    ext_cats[ext_key] = copy.deepcopy(ext_val)
                enabled_count += 1
            self.settings.EXTENSION_CATEGORIES = ext_cats
            self.settings.DISABLED_EXTENSION_CATEGORIES = {}

        policies = [
            copy.deepcopy(p) for p in (getattr(self.settings, "POLICIES", []) or [])
        ]
        pol_changed = False
        for pol in policies:
            if isinstance(pol, dict) and pol.get("enabled", True) is False:
                pol["enabled"] = True
                pol_changed = True
                enabled_count += 1
        if pol_changed:
            self.settings.POLICIES = policies

        if enabled_count == 0:
            self.announce("No disabled rules to enable.")
            return

        if hasattr(self.settings, "flush"):
            self.settings.flush()
        self._on_rules_mutated(preserve_focus=False)
        msg = f"Enabled {enabled_count} disabled rule(s)."
        self.announce(msg)
        if hasattr(self.app, "notify"):
            self.app.notify(msg)

    @on(DataTable.RowHighlighted, "#rules-table")
    def on_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Update docked detail pane when the highlighted rule row changes."""
        row_idx = event.cursor_row
        if 0 <= row_idx < len(self._filtered_rules_data):
            self._update_detail_pane(self._filtered_rules_data[row_idx])
        else:
            self._update_detail_pane(None)

    @on(DataTable.RowSelected, "#rules-table")
    def on_row_selected(self, event: DataTable.RowSelected) -> None:
        """Trigger editing when pressing Enter on a rule row."""
        self.action_edit_rule()

    @staticmethod
    def _pop_case_insensitive_keys(mapping: dict[str, str], query: str) -> str | None:
        """Remove exact and case-insensitive matches of ``query`` from ``mapping`` and return first value."""
        found_val: str | None = None
        if query in mapping:
            found_val = mapping.pop(query)
        q_lower = str(query).lower()
        for existing_key in [k for k in mapping if str(k).lower() == q_lower]:
            val = mapping.pop(existing_key)
            if found_val is None:
                found_val = val
        return found_val

    def _upsert_deduped_rule_map(
        self,
        active_attr: str,
        disabled_attr: str,
        *,
        new_key: str,
        target: str,
        is_active: bool,
        old_key: str | None = None,
    ) -> None:
        """Write ``new_key -> target`` while clearing duplicates across active and disabled maps."""
        active_map = dict(getattr(self.settings, active_attr, {}) or {})
        disabled_map = dict(getattr(self.settings, disabled_attr, {}) or {})
        if old_key is not None and old_key != new_key:
            active_map.pop(old_key, None)
            disabled_map.pop(old_key, None)
        self._pop_case_insensitive_keys(active_map, new_key)
        self._pop_case_insensitive_keys(disabled_map, new_key)
        if is_active:
            active_map[new_key] = target
        else:
            disabled_map[new_key] = target
        setattr(self.settings, active_attr, active_map)
        setattr(self.settings, disabled_attr, disabled_map)

    @on(Button.Pressed, "#btn-toggle-rule")
    def action_toggle_rule(self) -> None:
        """Toggle active/disabled status of selected rule."""
        rule = self._get_selected_rule()
        if not rule:
            self.announce("No rule selected to toggle.")
            return

        if rule["kind"] == "keyword":
            kw = rule["original_key"]
            kw_rules = dict(getattr(self.settings, "KEYWORD_RULES", {}) or {})
            dis_rules = dict(getattr(self.settings, "DISABLED_KEYWORD_RULES", {}) or {})

            if rule.get("enabled", rule["status"] == "Active"):
                target = self._pop_case_insensitive_keys(kw_rules, kw)
                if target is None:
                    target = rule["target_folder"]
                self._pop_case_insensitive_keys(dis_rules, kw)
                dis_rules[kw] = target
                new_status = "Disabled"
            else:
                target = self._pop_case_insensitive_keys(dis_rules, kw)
                if target is None:
                    target = rule["target_folder"]
                self._pop_case_insensitive_keys(kw_rules, kw)
                kw_rules[kw] = target
                new_status = "Active"

            self.settings.KEYWORD_RULES = kw_rules
            self.settings.DISABLED_KEYWORD_RULES = dis_rules
            if hasattr(self.settings, "flush"):
                self.settings.flush()
            msg = f"Toggled keyword rule '{kw}' to {new_status}."
        elif rule["kind"] == "learned":
            kw = rule["original_key"]
            learned_rules = dict(getattr(self.settings, "LEARNED_RULES", {}) or {})
            dis_learned = dict(
                getattr(self.settings, "DISABLED_LEARNED_RULES", {}) or {}
            )
            if rule.get("enabled", rule["status"] == "Active"):
                target = self._pop_case_insensitive_keys(learned_rules, kw)
                if target is None:
                    target = rule["target_folder"]
                self._pop_case_insensitive_keys(dis_learned, kw)
                dis_learned[kw] = target
                new_status = "Disabled"
            else:
                target = self._pop_case_insensitive_keys(dis_learned, kw)
                if target is None:
                    target = rule["target_folder"]
                self._pop_case_insensitive_keys(learned_rules, kw)
                learned_rules[kw] = target
                new_status = "Active"
            self.settings.LEARNED_RULES = learned_rules
            self.settings.DISABLED_LEARNED_RULES = dis_learned
            if hasattr(self.settings, "flush"):
                self.settings.flush()
            msg = f"Toggled learned rule '{kw}' to {new_status}."
        elif rule["kind"] == "extension":
            ext_key = rule["original_key"]
            act_ext = copy.deepcopy(
                dict(getattr(self.settings, "EXTENSION_CATEGORIES", {}) or {})
            )
            dis_ext = copy.deepcopy(
                dict(getattr(self.settings, "DISABLED_EXTENSION_CATEGORIES", {}) or {})
            )
            if rule.get("enabled", rule["status"] == "Active"):
                val = act_ext.pop(ext_key, copy.deepcopy(rule.get("original_value")))
                if (
                    ext_key in dis_ext
                    and isinstance(dis_ext[ext_key], list)
                    and isinstance(val, list)
                ):
                    merged = list(dis_ext[ext_key])
                    for item in val:
                        if item not in merged:
                            merged.append(item)
                    dis_ext[ext_key] = merged
                else:
                    dis_ext[ext_key] = val
                new_status = "Disabled"
            else:
                val = dis_ext.pop(ext_key, copy.deepcopy(rule.get("original_value")))
                if (
                    ext_key in act_ext
                    and isinstance(act_ext[ext_key], list)
                    and isinstance(val, list)
                ):
                    merged = list(act_ext[ext_key])
                    for item in val:
                        if item not in merged:
                            merged.append(item)
                    act_ext[ext_key] = merged
                else:
                    act_ext[ext_key] = val
                new_status = "Active"
            self.settings.EXTENSION_CATEGORIES = act_ext
            self.settings.DISABLED_EXTENSION_CATEGORIES = dis_ext
            if hasattr(self.settings, "flush"):
                self.settings.flush()
            msg = f"Toggled extension rule '{rule['pattern']}' to {new_status}."
        elif rule["kind"] == "policy":
            policies = [
                copy.deepcopy(p) for p in getattr(self.settings, "POLICIES", []) or []
            ]
            idx = rule["policy_idx"]
            if 0 <= idx < len(policies):
                curr = policies[idx].get("enabled", True)
                policies[idx]["enabled"] = not curr
                new_status = "Active" if not curr else "Disabled"
                self.settings.POLICIES = policies
                if hasattr(self.settings, "flush"):
                    self.settings.flush()
                msg = f"Toggled policy '{rule['pattern']}' to {new_status}."
            else:
                return
        else:
            return

        self._on_rules_mutated(preserve_focus=True)
        self.announce(msg)
        if hasattr(self.app, "notify"):
            self.app.notify(msg)

    @on(Button.Pressed, "#btn-add-rule")
    def action_add_rule(self) -> None:
        """Open editor modal to add a new keyword rule or compound policy."""

        def on_rule_added(result: dict | None) -> None:
            if not result:
                return
            res_kind = result.get(
                "kind", "policy" if result.get("is_policy") else "keyword"
            )
            pattern = result["pattern"]
            target = result["target"]

            if res_kind == "policy":
                pol_payload = copy.deepcopy(
                    result.get("policy")
                    or {
                        "type": "keyword",
                        "expression": pattern,
                        "target_path": target,
                        "priority": 0,
                        "halting": False,
                        "enabled": True,
                    }
                )
                policies = [
                    copy.deepcopy(p)
                    for p in getattr(self.settings, "POLICIES", []) or []
                ]
                policies.append(pol_payload)
                self.settings.POLICIES = policies
                if hasattr(self.settings, "flush"):
                    self.settings.flush()
                msg = f"Added policy '{pattern}' (priority {pol_payload.get('priority', 0)})."
            else:
                self._upsert_deduped_rule_map(
                    "KEYWORD_RULES",
                    "DISABLED_KEYWORD_RULES",
                    new_key=pattern,
                    target=target,
                    is_active=True,
                )
                if hasattr(self.settings, "flush"):
                    self.settings.flush()
                msg = f"Added rule '{pattern}' routing to '{target}'."

            self._on_rules_mutated(preserve_focus=False)
            masked_now = [
                r
                for r in self._rules_data
                if r.get("masked_by") and r.get("pattern") == pattern
            ]
            if masked_now:
                msg = f"{msg} Warning: masked by higher-priority rule '{masked_now[0]['masked_by']}'."
            self.announce(msg)
            if hasattr(self.app, "notify"):
                self.app.notify(msg)

        preview_base_dir, preview_source_dirs = self._resolve_preview_workspace()
        self.app.push_screen(
            RuleEditModal(
                title="Add Rule",
                settings=self.settings,
                base_dir=preview_base_dir,
                source_dirs=preview_source_dirs,
                db=getattr(self.app, "db", None),
            ),
            on_rule_added,
        )

    @on(Button.Pressed, "#btn-edit-rule")
    def action_edit_rule(self) -> None:
        """Open editor modal to edit the selected keyword rule or policy."""
        rule = self._get_selected_rule()
        if not rule:
            self.announce("No rule selected to edit.")
            return

        def on_rule_edited(result: dict | None) -> None:
            if not result:
                return
            from app.core.rule_scopes import ScopedSettingsView, _policy_identity_key

            is_folder_scoped = isinstance(self.settings, ScopedSettingsView)
            was_inherited = is_folder_scoped and rule.get("origin") in (
                "Global",
                "Override",
            )
            old_pattern_label = str(rule.get("pattern", ""))
            res_kind = result.get(
                "kind",
                "policy"
                if (result.get("is_policy") and isinstance(result.get("policy"), dict))
                else rule["kind"],
            )
            new_pattern = result["pattern"]
            new_target = result["target"]

            if rule["kind"] == "policy" and res_kind == "policy":
                policies = [
                    copy.deepcopy(p)
                    for p in getattr(self.settings, "POLICIES", []) or []
                ]
                idx = rule["policy_idx"]
                if 0 <= idx < len(policies):
                    old_pol_id = _policy_identity_key(policies[idx])
                    if "policy" in result and isinstance(result["policy"], dict):
                        updated_pol = copy.deepcopy(policies[idx])
                        updated_pol.update(copy.deepcopy(result["policy"]))
                        for opt_key in (
                            "action",
                            "rename_pattern",
                            "match_mode",
                            "conditions",
                            "negate",
                            "regex",
                            "case_sensitive",
                        ):
                            if opt_key not in result["policy"]:
                                updated_pol.pop(opt_key, None)
                        policies[idx] = updated_pol
                    else:
                        policies[idx]["expression"] = new_pattern
                        policies[idx]["target_path"] = new_target
                    new_pol_id = _policy_identity_key(policies[idx])
                    self.settings.POLICIES = policies
                    if hasattr(self.settings, "flush"):
                        self.settings.flush()
                    if was_inherited and old_pol_id != new_pol_id:
                        msg = (
                            f"Suppressed global policy '{old_pattern_label}' in folder scope "
                            f"and saved '{new_pattern}' (global rule unchanged)."
                        )
                    elif was_inherited:
                        msg = f"Overrode global policy '{new_pattern}' in folder scope (global rule unchanged)."
                    else:
                        msg = f"Updated policy '{new_pattern}'."
                else:
                    return
            elif (
                rule["kind"] in ("keyword", "learned", "extension")
                and res_kind == "policy"
            ):
                old_key = rule["original_key"]
                is_active = bool(rule.get("enabled", rule["status"] == "Active"))
                if rule["kind"] == "learned":
                    d_name = "LEARNED_RULES" if is_active else "DISABLED_LEARNED_RULES"
                elif rule["kind"] == "extension":
                    d_name = (
                        "EXTENSION_CATEGORIES"
                        if is_active
                        else "DISABLED_EXTENSION_CATEGORIES"
                    )
                else:
                    d_name = "KEYWORD_RULES" if is_active else "DISABLED_KEYWORD_RULES"
                r_dict = copy.deepcopy(dict(getattr(self.settings, d_name, {}) or {}))
                r_dict.pop(old_key, None)
                setattr(self.settings, d_name, r_dict)
                policies = [
                    copy.deepcopy(p)
                    for p in getattr(self.settings, "POLICIES", []) or []
                ]
                new_pol = copy.deepcopy(result["policy"])
                new_pol["enabled"] = is_active
                policies.append(new_pol)
                self.settings.POLICIES = policies
                if hasattr(self.settings, "flush"):
                    self.settings.flush()
                if was_inherited:
                    msg = (
                        f"Suppressed global rule '{old_pattern_label}' in folder scope "
                        f"and saved policy '{new_pattern}' (global rule unchanged)."
                    )
                else:
                    msg = f"Converted rule '{new_pattern}' into a policy."
            elif rule["kind"] == "policy" and res_kind == "keyword":
                policies = [
                    copy.deepcopy(p)
                    for p in getattr(self.settings, "POLICIES", []) or []
                ]
                idx = rule["policy_idx"]
                if 0 <= idx < len(policies):
                    was_enabled = bool(policies[idx].get("enabled", True))
                    policies.pop(idx)
                    self.settings.POLICIES = policies
                    self._upsert_deduped_rule_map(
                        "KEYWORD_RULES",
                        "DISABLED_KEYWORD_RULES",
                        new_key=new_pattern,
                        target=new_target,
                        is_active=was_enabled,
                    )
                    if hasattr(self.settings, "flush"):
                        self.settings.flush()
                    if was_inherited:
                        msg = (
                            f"Suppressed global policy '{old_pattern_label}' in folder scope "
                            f"and saved keyword rule '{new_pattern}' (global rule unchanged)."
                        )
                    else:
                        msg = f"Converted policy '{new_pattern}' into a keyword rule."
                else:
                    return
            elif rule["kind"] == "keyword":
                old_key = rule["original_key"]
                is_active = bool(rule.get("enabled", rule["status"] == "Active"))
                self._upsert_deduped_rule_map(
                    "KEYWORD_RULES",
                    "DISABLED_KEYWORD_RULES",
                    new_key=new_pattern,
                    target=new_target,
                    is_active=is_active,
                    old_key=old_key,
                )
                if hasattr(self.settings, "flush"):
                    self.settings.flush()
                if was_inherited and old_key != new_pattern:
                    msg = (
                        f"Suppressed global rule '{old_key}' in folder scope and saved "
                        f"'{new_pattern}' -> '{new_target}' (global rule unchanged)."
                    )
                elif was_inherited:
                    msg = f"Overrode global rule '{new_pattern}' in folder scope to '{new_target}'."
                else:
                    msg = (
                        f"Updated rule '{new_pattern}' target folder to '{new_target}'."
                    )
            elif rule["kind"] == "learned":
                old_key = rule["original_key"]
                is_active = bool(rule.get("enabled", rule["status"] == "Active"))
                src_dict_name = (
                    "LEARNED_RULES" if is_active else "DISABLED_LEARNED_RULES"
                )
                if res_kind == "keyword":
                    learned_dict = dict(getattr(self.settings, src_dict_name, {}) or {})
                    learned_dict.pop(old_key, None)
                    setattr(self.settings, src_dict_name, learned_dict)
                    self._upsert_deduped_rule_map(
                        "KEYWORD_RULES",
                        "DISABLED_KEYWORD_RULES",
                        new_key=new_pattern,
                        target=new_target,
                        is_active=is_active,
                    )
                    if was_inherited:
                        msg = (
                            f"Suppressed global learned rule '{old_key}' in folder scope "
                            f"and saved keyword rule '{new_pattern}' (global rule unchanged)."
                        )
                    else:
                        msg = f"Converted learned rule '{new_pattern}' into a keyword rule."
                else:
                    self._upsert_deduped_rule_map(
                        "LEARNED_RULES",
                        "DISABLED_LEARNED_RULES",
                        new_key=new_pattern,
                        target=new_target,
                        is_active=is_active,
                        old_key=old_key,
                    )
                    if was_inherited and old_key != new_pattern:
                        msg = (
                            f"Suppressed global learned rule '{old_key}' in folder scope and saved "
                            f"'{new_pattern}' -> '{new_target}' (global rule unchanged)."
                        )
                    elif was_inherited:
                        msg = f"Overrode global learned rule '{new_pattern}' in folder scope to '{new_target}'."
                    else:
                        msg = f"Updated learned rule '{new_pattern}' target folder to '{new_target}'."
                if hasattr(self.settings, "flush"):
                    self.settings.flush()
            elif rule["kind"] == "extension":
                old_key = rule["original_key"]
                is_active = bool(rule.get("enabled", rule["status"] == "Active"))
                src_dict_name = (
                    "EXTENSION_CATEGORIES"
                    if is_active
                    else "DISABLED_EXTENSION_CATEGORIES"
                )
                ext_dict = copy.deepcopy(
                    dict(getattr(self.settings, src_dict_name, {}) or {})
                )
                ext_dict.pop(old_key, None)
                if res_kind == "keyword":
                    setattr(self.settings, src_dict_name, ext_dict)
                    self._upsert_deduped_rule_map(
                        "KEYWORD_RULES",
                        "DISABLED_KEYWORD_RULES",
                        new_key=new_pattern,
                        target=new_target,
                        is_active=is_active,
                    )
                    if was_inherited:
                        msg = (
                            f"Suppressed global extension rule '{old_pattern_label}' in folder scope "
                            f"and saved keyword rule '{new_pattern}' (global rule unchanged)."
                        )
                    else:
                        msg = f"Converted extension rule '{new_pattern}' into a keyword rule."
                else:
                    parsed_exts = RuleEditModal._parse_extension_patterns(new_pattern)
                    if not parsed_exts:
                        return
                    if rule.get("ext_shape") == "category":
                        if new_target in ext_dict and isinstance(
                            ext_dict[new_target], (list, tuple, set)
                        ):
                            merged = list(ext_dict[new_target])
                            for item in parsed_exts:
                                if item not in merged:
                                    merged.append(item)
                            ext_dict[new_target] = merged
                        else:
                            ext_dict[new_target] = parsed_exts
                        new_ext_key = new_target
                    else:
                        for ext_item in parsed_exts:
                            ext_dict[ext_item] = new_target
                        new_ext_key = parsed_exts[0]
                    setattr(self.settings, src_dict_name, ext_dict)
                    if was_inherited and old_key != new_ext_key:
                        msg = (
                            f"Suppressed global extension rule '{old_pattern_label}' in folder scope "
                            f"and saved '{', '.join(parsed_exts)}' -> '{new_target}' (global rule unchanged)."
                        )
                    elif was_inherited:
                        msg = f"Overrode global extension rule '{', '.join(parsed_exts)}' in folder scope to '{new_target}'."
                    else:
                        msg = f"Updated extension rule '{', '.join(parsed_exts)}' target folder to '{new_target}'."
                if hasattr(self.settings, "flush"):
                    self.settings.flush()
            else:
                return

            self._on_rules_mutated(preserve_focus=True)
            self.announce(msg)
            if hasattr(self.app, "notify"):
                self.app.notify(msg)

        orig_raw = rule.get("original")
        orig_pol: dict[str, Any] = (
            copy.deepcopy(orig_raw) if isinstance(orig_raw, dict) else {}
        )
        preview_base_dir, preview_source_dirs = self._resolve_preview_workspace()
        self.app.push_screen(
            RuleEditModal(
                title=f"Edit Rule: {rule['pattern']}",
                pattern=rule["pattern"],
                target_folder=rule["target_folder"],
                policy=orig_pol if rule["kind"] == "policy" else None,
                rule_kind=rule["kind"],
                policy_type=str(orig_pol.get("type", "keyword")),
                priority=int(orig_pol.get("priority", rule.get("priority", 0)) or 0),
                halting=bool(orig_pol.get("halting", False)),
                action=str(orig_pol.get("action") or ""),
                enabled=bool(rule.get("enabled", True)),
                settings=self.settings,
                base_dir=preview_base_dir,
                source_dirs=preview_source_dirs,
                db=getattr(self.app, "db", None),
                rename_pattern=str(
                    orig_pol.get("rename_pattern") or rule.get("rename_pattern") or ""
                ),
            ),
            on_rule_edited,
        )

    @on(Button.Pressed, "#btn-delete-rule")
    def action_delete_rule(self) -> None:
        """Delete selected rule after user confirmation."""
        rule = self._get_selected_rule()
        if not rule:
            self.announce("No rule selected to delete.")
            return

        pattern = rule["pattern"]

        def on_confirmed(confirmed: bool | None) -> None:
            if not confirmed:
                return
            from app.core.rule_scopes import ScopedSettingsView

            is_folder_scoped = isinstance(self.settings, ScopedSettingsView)
            was_inherited = is_folder_scoped and rule.get("origin") in (
                "Global",
                "Override",
            )

            def _delete_msg(kind_label: str) -> str:
                if was_inherited:
                    return (
                        f"Suppressed global {kind_label} '{pattern}' in folder scope "
                        "(global rule unchanged)."
                    )
                if is_folder_scoped:
                    return f"Deleted folder-local {kind_label} '{pattern}' from folder scope."
                return f"Deleted {kind_label} '{pattern}' from settings."

            if rule["kind"] == "keyword":
                key = rule["original_key"]
                is_active = rule.get("enabled", rule["status"] == "Active")
                dict_name = "KEYWORD_RULES" if is_active else "DISABLED_KEYWORD_RULES"
                rules_dict = dict(getattr(self.settings, dict_name, {}) or {})
                rules_dict.pop(key, None)
                setattr(self.settings, dict_name, rules_dict)
                if hasattr(self.settings, "flush"):
                    self.settings.flush()
                msg = _delete_msg("rule")
            elif rule["kind"] == "learned":
                key = rule["original_key"]
                is_active = bool(rule.get("enabled", rule["status"] == "Active"))
                dict_name = "LEARNED_RULES" if is_active else "DISABLED_LEARNED_RULES"
                learned_dict = dict(getattr(self.settings, dict_name, {}) or {})
                learned_dict.pop(key, None)
                setattr(self.settings, dict_name, learned_dict)
                if hasattr(self.settings, "flush"):
                    self.settings.flush()
                msg = _delete_msg("learned rule")
            elif rule["kind"] == "extension":
                key = rule["original_key"]
                is_active = bool(rule.get("enabled", rule["status"] == "Active"))
                dict_name = (
                    "EXTENSION_CATEGORIES"
                    if is_active
                    else "DISABLED_EXTENSION_CATEGORIES"
                )
                ext_dict = copy.deepcopy(
                    dict(getattr(self.settings, dict_name, {}) or {})
                )
                ext_dict.pop(key, None)
                setattr(self.settings, dict_name, ext_dict)
                if hasattr(self.settings, "flush"):
                    self.settings.flush()
                msg = _delete_msg("extension rule")
            elif rule["kind"] == "policy":
                policies = [
                    copy.deepcopy(p)
                    for p in getattr(self.settings, "POLICIES", []) or []
                ]
                idx = rule["policy_idx"]
                if 0 <= idx < len(policies):
                    policies.pop(idx)
                    self.settings.POLICIES = policies
                    if hasattr(self.settings, "flush"):
                        self.settings.flush()
                    msg = _delete_msg("policy")
                else:
                    return
            else:
                return

            self._on_rules_mutated(preserve_focus=True)
            self.announce(msg)
            if hasattr(self.app, "notify"):
                self.app.notify(msg)

        self.app.push_screen(
            DeleteRuleConfirmModal(rule_pattern=pattern),
            on_confirmed,
        )

    @on(Button.Pressed, "#btn-close-rules")
    def action_close(self) -> None:
        """Close active rule manager dialog and report whether rules changed."""
        self.announce("Closed active rule manager.")
        self.dismiss(self._mutated)

    def action_close_rules(self) -> None:
        """Close active rule manager (legacy alias)."""
        self.action_close()

    @on(events.DescendantFocus)
    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        """Announce focused controls for screen reader accessibility."""
        widget_id = getattr(event.widget, "id", None)
        if not widget_id:
            return

        focus_announcements = {
            "btn-filter-all": "All filter tab focused. Show all rules.",
            "btn-filter-active": "Active filter tab focused. Show only active rules.",
            "btn-filter-disabled": "Disabled filter tab focused. Show only disabled or staged rules.",
            "btn-filter-masked": "Masked filter tab focused. Show only rules masked by higher-priority rules.",
            "inp-rule-filter": "Rule search input focused. Filter rules by pattern or target folder.",
            "btn-enable-all-disabled": "Enable All Disabled button focused. Activate all disabled rules in one step.",
            "btn-import-rules": "Import Rules button focused. Import rules from Hazel, DropIt, or TagSpaces.",
            "btn-export-rules": "Export Rules button focused. Export active rules to Sortify JSON, Hazel, or DropIt.",
            "btn-browse-templates": "Browse Templates button focused. Browse and apply starter rule templates.",
            "btn-toggle-rule": "Toggle Status button focused. Toggle active or disabled status of selected rule.",
            "btn-delete-rule": "Delete Rule button focused. Delete selected rule after confirmation.",
            "btn-edit-rule": "Edit Rule button focused. Edit pattern or destination folder of selected rule.",
            "btn-add-rule": "Add Rule button focused. Add a new keyword rule.",
            "btn-close-rules": "Close button focused. Close active rule manager.",
            "rules-table": "Rules table focused. Select a rule to edit, toggle, or delete.",
        }
        msg = focus_announcements.get(widget_id)
        if msg:
            self.announce(msg)

    @on(Button.Pressed, "#btn-import-rules")
    def action_import_rules(self, from_character: object = False) -> None:
        """Open external rule importer modal."""
        if from_character is True and (
            not self._character_shortcuts_enabled()
            or self._is_character_input_focused()
        ):
            return
        self.announce("Opening external rule importer modal.")

        def on_import_closed(result: Any | None = None) -> None:
            if result is not None:
                self._on_rules_mutated(preserve_focus=True)
                msg = f"Imported rules merged into settings. Active rules count: {len(self._rules_data)}."
                self.announce(msg)
                if hasattr(self.app, "notify"):
                    self.app.notify(msg)
            else:
                self.announce("Returned to active rule manager.")

        self.app.push_screen(RuleImportModal(self.settings), on_import_closed)

    @on(Button.Pressed, "#btn-export-rules")
    def action_export_rules(self, from_character: object = False) -> None:
        """Open export rules modal."""
        if from_character is True and (
            not self._character_shortcuts_enabled()
            or self._is_character_input_focused()
        ):
            return
        self.announce("Opening export rules modal.")

        def on_export_closed(result: Path | None = None) -> None:
            self.announce("Returned to active rule manager.")

        self.app.push_screen(ExportRulesModal(self.settings), on_export_closed)

    @on(Button.Pressed, "#btn-browse-templates")
    def action_browse_templates(self, from_character: object = False) -> None:
        """Open starter rule template gallery modal."""
        if from_character is True and (
            not self._character_shortcuts_enabled()
            or self._is_character_input_focused()
        ):
            return
        self.announce("Opening starter rule template gallery modal.")
        before_snapshot = (
            dict(getattr(self.settings, "KEYWORD_RULES", {}) or {}),
            dict(getattr(self.settings, "DISABLED_KEYWORD_RULES", {}) or {}),
            dict(getattr(self.settings, "LEARNED_RULES", {}) or {}),
            dict(getattr(self.settings, "DISABLED_LEARNED_RULES", {}) or {}),
            copy.deepcopy(
                dict(getattr(self.settings, "EXTENSION_CATEGORIES", {}) or {})
            ),
            copy.deepcopy(
                dict(getattr(self.settings, "DISABLED_EXTENSION_CATEGORIES", {}) or {})
            ),
            [dict(p) for p in (getattr(self.settings, "POLICIES", []) or [])],
        )

        def on_gallery_closed(result: Any = None) -> None:
            after_snapshot = (
                dict(getattr(self.settings, "KEYWORD_RULES", {}) or {}),
                dict(getattr(self.settings, "DISABLED_KEYWORD_RULES", {}) or {}),
                dict(getattr(self.settings, "LEARNED_RULES", {}) or {}),
                dict(getattr(self.settings, "DISABLED_LEARNED_RULES", {}) or {}),
                copy.deepcopy(
                    dict(getattr(self.settings, "EXTENSION_CATEGORIES", {}) or {})
                ),
                copy.deepcopy(
                    dict(
                        getattr(self.settings, "DISABLED_EXTENSION_CATEGORIES", {})
                        or {}
                    )
                ),
                [dict(p) for p in (getattr(self.settings, "POLICIES", []) or [])],
            )
            if after_snapshot != before_snapshot:
                self._on_rules_mutated(preserve_focus=True)
            else:
                self._refresh_table(preserve_focus=True)
            msg = f"Updated rules table from settings. Total rules: {len(self._rules_data)}."
            self.announce(msg)

        self.app.push_screen(
            TemplateGalleryModal(self.settings, defer_rescan=True), on_gallery_closed
        )

    action_browse_rule_templates = action_browse_templates
    action_open_templates = action_browse_templates
    action_open_export_rules = action_export_rules
    action_open_rule_import = action_import_rules
