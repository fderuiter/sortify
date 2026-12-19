"""Keyboard shortcut cheat sheet and offline troubleshooting help dialogs."""

import asyncio
import contextlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from textual import on
from textual.app import AppError, ComposeResult, ScreenError
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Input, Label, Select, Static

from app.core.path_utils import get_base_path
from app.ui.command_registry import CheatSheetEntry, build_cheat_sheet_sections
from app.ui.heading import Heading
from app.ui.layout import ModalBox, ResponsiveModalScreen
from app.ui.markup_utils import literal_content
from app.ui.notifications import notify

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_IMAGE_LINE_RE = re.compile(r"^\s*!\[[^\]]*\]\([^)]+\)\s*$")


def slugify_heading(heading: str) -> str:
    """Slugify a Markdown heading text into a GitHub-compatible anchor."""
    slug = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return slug.replace(" ", "-")


def _fallback_section(anchor: str) -> tuple[str, str, bool]:
    title = (
        anchor.replace("-", " ").strip().title() if anchor else "Troubleshooting Guide"
    )
    body = (
        f"## {title}\n\n"
        "Local troubleshooting documentation could not be loaded for this topic.\n\n"
        "- Run `sortify --help` or `sortify undo --list` for CLI recovery options.\n"
        "- Select **Open in Browser** below if you want to view the online guide."
    )
    return title, body, False


@dataclass(frozen=True)
class TroubleshootingTopic:
    """Offline troubleshooting heading entry parsed from bundled ``docs/troubleshooting.md``."""

    title: str
    anchor: str
    level: int
    markdown: str
    search_text: str


def list_troubleshooting_topics(
    docs_path: Path | str | None = None,
) -> list[TroubleshootingTopic]:
    """Parse all ``##`` and ``###`` topics from bundled ``docs/troubleshooting.md`` offline."""
    resolved_path = (
        Path(docs_path)
        if docs_path is not None
        else Path(get_base_path()) / "docs" / "troubleshooting.md"
    )
    try:
        raw_text = resolved_path.read_text(encoding="utf-8")
    except OSError:
        return []

    lines = [line for line in raw_text.splitlines() if not _IMAGE_LINE_RE.match(line)]
    if not lines:
        return []

    headings: list[tuple[int, int, str]] = []
    in_fence = False
    for idx, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _HEADING_RE.match(line)
        if match:
            level = len(match.group(1))
            if level in (2, 3):
                headings.append((idx, level, match.group(2).strip()))

    topics: list[TroubleshootingTopic] = []
    for start_idx, level, heading_text in headings:
        captured: list[str] = [lines[start_idx]]
        fence_open = False
        for next_line in lines[start_idx + 1 :]:
            if next_line.lstrip().startswith("```"):
                fence_open = not fence_open
                captured.append(next_line)
                continue
            if not fence_open:
                next_match = _HEADING_RE.match(next_line)
                if next_match and len(next_match.group(1)) <= level:
                    break
            captured.append(next_line)

        clean_title = heading_text.strip('"')
        anchor = slugify_heading(heading_text)
        section_md = "\n".join(captured).strip()
        topics.append(
            TroubleshootingTopic(
                title=clean_title,
                anchor=anchor,
                level=level,
                markdown=section_md,
                search_text=f"{clean_title}\n{anchor}\n{section_md}".lower(),
            )
        )
    return topics


def extract_troubleshooting_section(
    help_url: str | None = None,
    docs_path: Path | str | None = None,
) -> tuple[str, str, bool]:
    """Extract a Markdown section matching ``#anchor`` from bundled ``docs/troubleshooting.md``.

    Returns ``(section_title, section_markdown, found_exact)``.
    """
    anchor = ""
    if help_url and "#" in help_url:
        _, _, raw_anchor = help_url.partition("#")
        anchor = raw_anchor.strip().lower()

    resolved_path = (
        Path(docs_path)
        if docs_path is not None
        else Path(get_base_path()) / "docs" / "troubleshooting.md"
    )

    try:
        raw_text = resolved_path.read_text(encoding="utf-8")
    except OSError:
        return _fallback_section(anchor)

    lines = [line for line in raw_text.splitlines() if not _IMAGE_LINE_RE.match(line)]
    if not lines:
        return _fallback_section(anchor)

    if not anchor:
        doc_title = "Troubleshooting Guide"
        for line in lines:
            match = _HEADING_RE.match(line)
            if match and len(match.group(1)) == 1:
                doc_title = match.group(2).strip()
                break
        return doc_title, "\n".join(lines).strip(), True

    in_fence = False
    capturing = False
    target_level = 0
    section_title = ""
    captured: list[str] = []

    for line in lines:
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            if capturing:
                captured.append(line)
            continue

        if not in_fence:
            match = _HEADING_RE.match(line)
            if match:
                level = len(match.group(1))
                heading_text = match.group(2).strip()
                if capturing:
                    if level <= target_level:
                        break
                    captured.append(line)
                    continue
                if slugify_heading(heading_text) == anchor:
                    capturing = True
                    target_level = level
                    section_title = heading_text.strip('"')
                    captured.append(line)
                    continue

        if capturing:
            captured.append(line)

    if not capturing or not captured:
        return _fallback_section(anchor)

    return section_title, "\n".join(captured).strip(), True


class ShortcutCheatSheetModal(ResponsiveModalScreen[None]):
    """Modal dialog displaying categorized TUI keyboard shortcuts cheat sheet."""

    CHARACTER_ONLY_ACTIONS: ClassVar[frozenset[str]] = frozenset({"focus_filter"})
    CHARACTER_TRIGGERED_ACTIONS: ClassVar[frozenset[str]] = frozenset({"close"})

    BINDINGS = [
        Binding("escape", "close(False)", "Close dialog", show=True),
        Binding("question_mark", "close(True)", "Close dialog", show=False),
        Binding("f1", "close(False)", "Close dialog", show=False),
        Binding("slash", "focus_filter", "Filter shortcuts", show=False),
    ]

    MODAL_CSS = """
    .cheat-sheet-filter {
        margin-bottom: 1;
    }
    .section-title {
        text-style: bold;
        color: $primary-lighten-2;
        margin-top: 1;
        margin-bottom: 0;
    }
    .shortcut-row {
        margin-bottom: 0;
    }
    .cheat-sheet-empty {
        color: $text-muted;
        text-style: italic;
        margin-top: 1;
    }
    .hidden {
        display: none;
    }
    .button-row {
        min-height: 3;
    }
    Button:focus, Input:focus, Select:focus {
        border: heavy $accent;
        text-style: bold;
    }
    ShortcutCheatSheetModal {
        &.compact .cheat-sheet-filter {
            margin-bottom: 0;
        }
        &.compact .section-title {
            margin-top: 0;
        }
    }
    """

    def __init__(
        self,
        name: str | None = None,
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        super().__init__(name=name, id=id, classes=classes)
        self._sections: list[tuple[str, list[CheatSheetEntry]]] = (
            build_cheat_sheet_sections()
        )
        self._section_nodes: list[
            tuple[Heading, str, list[tuple[Label, CheatSheetEntry]]]
        ] = []
        self._last_filter_query: str | None = None

    def compose(self) -> ComposeResult:
        """Compose shortcut cheat sheet modal children from the shared command registry."""
        self._section_nodes = []
        with ModalBox(classes="modal-box"):
            yield Heading(
                "Keyboard Shortcuts Cheat Sheet [? / F1]",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            filter_input = Input(
                placeholder="Filter shortcuts by key, action, or section...",
                id="cheat-sheet-filter",
                classes="cheat-sheet-filter",
            )
            filter_input.tooltip = (
                "Filter keyboard shortcuts by key, description, or section"
            )
            self.watch(filter_input, "value", self._on_watched_filter_value, init=False)
            yield filter_input

            with Vertical(classes="modal-body"):
                for section_title, entries in self._sections:
                    heading = Heading(
                        f"{section_title}:", level=2, classes="section-title"
                    )
                    yield heading
                    row_nodes: list[tuple[Label, CheatSheetEntry]] = []
                    for entry in entries:
                        row_text = f"  {entry.shortcut:<12} - {entry.description}"
                        lbl = Label(literal_content(row_text), classes="shortcut-row")
                        yield lbl
                        row_nodes.append((lbl, entry))
                    self._section_nodes.append((heading, section_title, row_nodes))

                yield Label(
                    "No matching shortcuts found",
                    id="cheat-sheet-empty",
                    classes="cheat-sheet-empty hidden",
                )

            with Horizontal(classes="button-row"):
                btn_close = Button("Close", id="btn-close", variant="primary")
                btn_close.tooltip = "Close keyboard shortcut cheat sheet modal dialog"
                yield btn_close

    def on_mount(self) -> None:
        """Focus close button on mount and emit screen reader announcement."""
        super().on_mount()
        self.query_one("#btn-close", Button).focus()
        self.announce("Opened keyboard shortcut cheat sheet dialog.")

    def _apply_filter_query(self, raw_query: str, *, announce: bool = False) -> None:
        """Filter rendered cheat sheet sections and shortcut rows live."""
        query = raw_query.strip().lower()
        if self._last_filter_query == query:
            return
        self._last_filter_query = query

        visible_rows = 0
        for heading, section_title, row_nodes in self._section_nodes:
            section_matches = bool(query) and query in section_title.lower()
            section_has_visible = False
            for lbl, entry in row_nodes:
                row_matches = (
                    not query
                    or section_matches
                    or query in entry.shortcut.lower()
                    or query in entry.description.lower()
                )
                if row_matches:
                    lbl.remove_class("hidden")
                    section_has_visible = True
                    visible_rows += 1
                else:
                    lbl.add_class("hidden")
            if section_has_visible:
                heading.remove_class("hidden")
            else:
                heading.add_class("hidden")

        empty_matches = self.query("#cheat-sheet-empty")
        if empty_matches:
            empty_lbl = empty_matches.first(Label)
            if visible_rows == 0:
                empty_lbl.remove_class("hidden")
            else:
                empty_lbl.add_class("hidden")

        if announce:
            self.announce(
                f"{visible_rows} matching shortcut(s) found.",
                priority="polite",
            )

    def _on_watched_filter_value(self, value: str) -> None:
        """Update visible shortcut rows synchronously when filter input value changes."""
        if self._section_nodes:
            self._apply_filter_query(value, announce=False)

    @on(Input.Changed, "#cheat-sheet-filter")
    def _on_filter_changed(self, event: Input.Changed) -> None:
        """Filter cheat sheet rows live as the user types."""
        self._apply_filter_query(event.value, announce=True)

    def action_focus_filter(self) -> None:
        """Focus the shortcut filter input when / is pressed outside a text input."""
        if self._is_character_input_focused():
            return
        self.query_one("#cheat-sheet-filter", Input).focus()

    @on(Button.Pressed, "#btn-close")
    def action_close(self, from_character: object = False) -> None:
        """Close shortcut cheat sheet modal."""
        if from_character is True and (
            not self._character_shortcuts_enabled()
            or self._is_character_input_focused()
        ):
            return
        self.announce("Closed keyboard shortcut cheat sheet dialog.")
        self.dismiss(None)


class TroubleshootingHelpModal(ResponsiveModalScreen[None]):
    """Offline contextual troubleshooting viewer backed by bundled ``docs/`` guides."""

    CHARACTER_ONLY_ACTIONS: ClassVar[frozenset[str]] = frozenset({"focus_search"})
    CHARACTER_TRIGGERED_ACTIONS: ClassVar[frozenset[str]] = frozenset({"close"})

    BINDINGS = [
        Binding("escape", "close(False)", "Close dialog", show=True),
        Binding("question_mark", "close(True)", "Close dialog", show=False),
        Binding("f1", "close(False)", "Close dialog", show=False),
        Binding("slash", "focus_search", "Search topics", show=False),
    ]

    MODAL_CSS = """
    .modal-box {
        max-width: 88;
    }
    .help-controls {
        width: 100%;
        height: auto;
        margin-bottom: 1;
    }
    #help-search-input {
        width: 1fr;
        margin-right: 1;
    }
    #help-topic-select {
        width: 34;
    }
    .help-health-panel {
        width: 100%;
        height: auto;
        border: round $panel-lighten-2;
        padding: 0 1;
        margin-bottom: 1;
    }
    .help-health-header {
        width: 100%;
        height: auto;
        align-vertical: middle;
    }
    #help-health-summary {
        width: 1fr;
        text-style: bold;
    }
    #btn-refresh-health {
        min-width: 10;
        height: 1;
        min-height: 1;
        border: none;
        padding: 0 1;
    }
    #help-health-details {
        width: 100%;
        height: auto;
        color: $text-muted;
    }
    .help-remediation-row {
        width: 100%;
        height: auto;
        margin-top: 1;
    }
    .help-remediation-row.hidden,
    .help-remediation-btn.hidden {
        display: none;
    }
    .help-remediation-btn {
        margin-right: 1;
        height: 1;
        min-height: 1;
        border: none;
        padding: 0 1;
    }
    .button-row {
        min-height: 3;
    }
    .button-row Button {
        margin-left: 1;
    }
    #btn-back.hidden {
        display: none;
    }
    Button:focus, Input:focus, Select:focus {
        border: heavy $accent;
        text-style: bold;
    }
    TroubleshootingHelpModal {
        background: rgba(0, 0, 0, 0.65);
        &.compact .modal-box, &.narrow .modal-box {
            max-height: 96%;
        }
        &.compact .help-controls, &.narrow .help-controls {
            margin-bottom: 0;
        }
        &.compact .help-health-panel, &.narrow .help-health-panel {
            margin-bottom: 0;
            padding: 0 1;
        }
        &.compact .help-remediation-row, &.narrow .help-remediation-row {
            margin-top: 0;
            layout: grid;
            grid-size: 2;
            grid-columns: 1fr 1fr;
            grid-gutter: 0 1;
        }
        &.compact .help-remediation-btn, &.narrow .help-remediation-btn {
            width: 100%;
            min-width: 0;
            margin-right: 0;
        }
        &.narrow #help-topic-select {
            width: 22;
        }
        &.compact .button-row, &.narrow .button-row {
            layout: grid;
            grid-size: 2;
            grid-columns: 1fr 1fr;
            grid-gutter: 0 1;
            height: auto;
        }
        &.compact .button-row Button, &.narrow .button-row Button {
            width: 100%;
            min-width: 0;
            margin-left: 0;
            padding: 0 1;
            height: 1;
            min-height: 1;
            border: none;
        }
    }
    """

    _REMEDIATION_ACTION_SPECS: ClassVar[tuple[tuple[str, str, str, str], ...]] = (
        (
            "open_model_manager",
            "btn-remediate-model-manager",
            "Open Model Manager",
            "Open Model Manager to download, verify, or configure AI runtimes",
        ),
        (
            "open_settings",
            "btn-remediate-settings",
            "Open Settings",
            "Open Settings to configure paths, consent, and preferences",
        ),
        (
            "open_active_rules",
            "btn-remediate-active-rules",
            "Open Active Rules",
            "Open Active Rules Manager to inspect or repair sorting rules",
        ),
    )

    _REMEDIATION_TUI_METHODS: ClassVar[dict[str, str]] = {
        "open_model_manager": "action_open_model_manager",
        "open_settings": "action_open_settings",
        "open_active_rules": "action_open_active_rules",
    }

    def __init__(
        self,
        help_url: str | None = None,
        docs_path: Path | str | None = None,
        anchor: str | None = None,
        focus_health: bool = False,
    ) -> None:
        super().__init__()
        from app.ui.notifications import TROUBLESHOOTING_URL

        if help_url is None and anchor:
            clean_anchor = anchor.lstrip("#").strip()
            resolved_url = f"{TROUBLESHOOTING_URL}#{clean_anchor}"
        else:
            resolved_url = help_url or TROUBLESHOOTING_URL

        self.help_url: str = resolved_url
        self.docs_path: Path | str | None = docs_path
        self._focus_health: bool = bool(focus_health)
        self.last_doctor_report: dict[str, Any] | None = None
        self._health_check_in_flight: bool = False
        self._current_doc_path: Path = (
            Path(docs_path).resolve()
            if docs_path is not None
            else (Path(get_base_path()) / "docs" / "troubleshooting.md").resolve()
        )
        self._docs_root: Path = (
            self._current_doc_path.parent.resolve()
            if docs_path is not None
            else (Path(get_base_path()) / "docs").resolve()
        )
        self._history: list[tuple[Path, str, str, str, str, bool]] = []
        _, _, raw_anchor = self.help_url.partition("#")
        self.section_anchor: str = raw_anchor.strip().lower()
        (
            self.section_title,
            self.section_markdown,
            self.section_found,
        ) = extract_troubleshooting_section(self.help_url, docs_path=docs_path)
        self._all_topics: list[TroubleshootingTopic] = list_troubleshooting_topics(
            docs_path=self._current_doc_path
        )
        self._filtered_topics: list[TroubleshootingTopic] = list(self._all_topics)
        self._last_search_query: str | None = None
        self._syncing_topic_select: bool = False
        self.last_exported_diagnostics_path: str | None = None
        self._diagnostics_export_in_flight: bool = False

    @staticmethod
    def _topic_option_label(topic: TroubleshootingTopic) -> str:
        """Format a topic option label distinguishing ``##`` and ``###`` headings."""
        if topic.level >= 3:
            return f"  - {topic.title}"
        return topic.title

    def _build_topic_options(
        self, topics: list[TroubleshootingTopic]
    ) -> list[tuple[Any, str]]:
        """Build Textual ``Select`` options for a list of troubleshooting topics."""
        return [
            (literal_content(self._topic_option_label(topic)), topic.anchor)
            for topic in topics
        ]

    def compose(self) -> ComposeResult:
        """Compose local troubleshooting section viewer, search filter, and navigation controls."""
        with ModalBox(classes="modal-box"):
            yield Heading(
                f"Troubleshooting: {self.section_title}",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Horizontal(classes="help-controls"):
                search_input = Input(
                    placeholder="Search topics (/)...",
                    id="help-search-input",
                    classes="help-search-input",
                )
                search_input.tooltip = (
                    "Filter offline troubleshooting topics by title or keyword (/)"
                )
                self.watch(
                    search_input, "value", self._on_watched_search_value, init=False
                )
                yield search_input

                topic_options = self._build_topic_options(self._filtered_topics)
                valid_anchors = {t.anchor for t in self._filtered_topics}
                initial_topic: Any = (
                    self.section_anchor
                    if self.section_anchor in valid_anchors
                    else Select.NULL
                )
                topic_select = Select(
                    topic_options,
                    value=initial_topic,
                    prompt="Jump to topic...",
                    allow_blank=True,
                    id="help-topic-select",
                    classes="help-topic-select",
                )
                topic_select.tooltip = "Jump to a troubleshooting section or subsection"
                yield topic_select

            with Vertical(id="help-health-panel", classes="help-health-panel"):
                with Horizontal(id="help-health-header", classes="help-health-header"):
                    yield Label(
                        "Live System Health: Checking...",
                        id="help-health-summary",
                    )
                    btn_refresh_health = Button(
                        "Refresh",
                        id="btn-refresh-health",
                        variant="default",
                    )
                    btn_refresh_health.tooltip = (
                        "Re-run offline system health diagnostics"
                    )
                    yield btn_refresh_health
                yield Static(
                    "Running offline checks for log, config, database, ONNX, GGUF, EasyOCR, and Whisper...",
                    id="help-health-details",
                )
                with Horizontal(
                    id="help-remediation-row",
                    classes="help-remediation-row hidden",
                ):
                    for (
                        _action_id,
                        btn_id,
                        label,
                        default_tip,
                    ) in self._REMEDIATION_ACTION_SPECS:
                        rem_btn = Button(
                            label,
                            id=btn_id,
                            variant="warning",
                            classes="help-remediation-btn hidden",
                        )
                        rem_btn.tooltip = default_tip
                        yield rem_btn

            with Vertical(classes="modal-body"):
                from textual.widgets import Markdown

                yield Markdown(
                    self.section_markdown,
                    id="help-markdown",
                    open_links=False,
                )
            with Horizontal(classes="button-row"):
                btn_back = Button(
                    "Back",
                    id="btn-back",
                    variant="default",
                    classes="hidden",
                )
                btn_back.tooltip = "Return to the previous help guide section"
                yield btn_back
                btn_shortcuts = Button(
                    "Keyboard Shortcuts",
                    id="btn-shortcuts",
                    variant="default",
                )
                btn_shortcuts.tooltip = "Open the keyboard shortcuts cheat sheet"
                yield btn_shortcuts
                btn_export = Button(
                    "Export Diagnostics",
                    id="btn-export-diagnostics",
                    variant="warning",
                )
                btn_export.tooltip = "Export scrubbed diagnostic log report"
                yield btn_export
                if self.help_url and self.help_url.startswith(("http:", "https:")):
                    btn_browser = Button(
                        "Open in Browser",
                        id="btn-open-browser",
                        variant="default",
                    )
                    btn_browser.tooltip = (
                        "Open online troubleshooting guide in external web browser"
                    )
                    yield btn_browser
                btn_close = Button("Close", id="btn-close", variant="primary")
                btn_close.tooltip = "Close troubleshooting help dialog"
                yield btn_close

    def on_mount(self) -> None:
        """Focus close or health refresh button on mount, announce, and run live checks asynchronously."""
        super().on_mount()
        if self._focus_health:
            self.query_one("#btn-refresh-health", Button).focus()
            self.announce(
                "Opened troubleshooting help with Live System Health focused."
            )
        else:
            self.query_one("#btn-close", Button).focus()
            self.announce(f"Opened troubleshooting help: {self.section_title}.")
        self._start_health_check(announce_result=self._focus_health)

    def _is_dom_active(self) -> bool:
        """Return True while the modal is attached to the app and not being pruned."""
        return bool(self.is_attached and not getattr(self, "_pruning", False))

    def on_unmount(self) -> None:
        """Cancel any pending live system health worker when the modal unmounts."""
        with contextlib.suppress(AppError, ScreenError, RuntimeError, LookupError):
            self.workers.cancel_group(self, "help-doctor-health")

    def _start_health_check(self, *, announce_result: bool = False) -> None:
        """Run ``collect_doctor_report`` off the UI thread via a Textual worker."""
        self.run_worker(
            self._load_doctor_health(announce_result=announce_result),
            exclusive=True,
            group="help-doctor-health",
        )

    @staticmethod
    def _format_health_summary_and_details(
        report: dict[str, Any],
    ) -> tuple[str, str, dict[str, str]]:
        """Build summary line, compact status line, and active remediation tips from a doctor report."""
        overall = str(report.get("status", "unknown")).upper()
        checks = report.get("checks")
        if not isinstance(checks, dict):
            checks = {}

        check_labels: tuple[tuple[str, str], ...] = (
            ("log", "Log"),
            ("config", "Config"),
            ("database", "DB"),
            ("model", "ONNX"),
            ("generative_naming", "GGUF"),
            ("easyocr", "EasyOCR"),
            ("whisper", "Whisper"),
        )
        segments: list[str] = []
        action_tips: dict[str, str] = {}
        non_ok_count = 0
        for key, label in check_labels:
            check = checks.get(key)
            if not isinstance(check, dict):
                continue
            status = str(check.get("status", "unknown"))
            segments.append(f"{label}: {status}")
            if status != "ok":
                non_ok_count += 1
                remediation = check.get("remediation")
                if isinstance(remediation, dict):
                    action_id = remediation.get("tui_action")
                    tip = str(remediation.get("summary") or "").strip()
                    if isinstance(action_id, str) and action_id not in action_tips:
                        action_tips[action_id] = tip

        if overall == "OK" and non_ok_count == 0:
            summary = "Live System Health: OK (all core and AI checks ready)"
        elif overall == "OK":
            summary = (
                f"Live System Health: OK (core ready; {non_ok_count} optional/missing)"
            )
        else:
            summary = (
                f"Live System Health: DEGRADED ({non_ok_count} check(s) need attention)"
            )

        details = " · ".join(segments) if segments else "No diagnostic checks returned."
        return summary, details, action_tips

    def _apply_doctor_report(self, report: dict[str, Any]) -> None:
        """Render doctor report statuses and remediation buttons into the Live System Health panel."""
        if not self._is_dom_active():
            return
        self.last_doctor_report = report
        summary, details, action_tips = self._format_health_summary_and_details(report)
        self.query_one("#help-health-summary", Label).update(literal_content(summary))
        self.query_one("#help-health-details", Static).update(literal_content(details))

        remediation_row = self.query_one("#help-remediation-row", Horizontal)
        any_visible = False
        for action_id, btn_id, _label, default_tip in self._REMEDIATION_ACTION_SPECS:
            btn = self.query_one(f"#{btn_id}", Button)
            if action_id in action_tips:
                btn.remove_class("hidden")
                btn.tooltip = action_tips[action_id] or default_tip
                any_visible = True
            else:
                btn.add_class("hidden")
                btn.tooltip = default_tip
        if any_visible:
            remediation_row.remove_class("hidden")
        else:
            remediation_row.add_class("hidden")

    async def _load_doctor_health(self, *, announce_result: bool = False) -> None:
        """Execute offline doctor checks in a background thread and update panel widgets."""
        if self._health_check_in_flight:
            return
        self._health_check_in_flight = True
        try:
            from app.core.diagnostics import collect_doctor_report

            app_obj = self._resolve_app_instance()
            settings_obj = getattr(app_obj, "settings", None)
            report = await asyncio.to_thread(
                collect_doctor_report, settings=settings_obj
            )
            if not self._is_dom_active():
                return
            self._apply_doctor_report(report)
            if announce_result:
                status_str = str(report.get("status", "unknown"))
                self.announce(
                    f"Live System Health updated: {status_str}.",
                    priority="polite",
                )
        except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
            if self._is_dom_active():
                self.query_one("#help-health-summary", Label).update(
                    literal_content("Live System Health: Unavailable")
                )
                self.query_one("#help-health-details", Static).update(
                    literal_content(f"Health probe error: {exc}")
                )
                if announce_result:
                    self.announce(
                        f"Live System Health check failed: {exc}",
                        priority="assertive",
                    )
        finally:
            self._health_check_in_flight = False

    @on(Button.Pressed, "#btn-refresh-health")
    def action_refresh_health(self) -> None:
        """Re-run offline live system health checks."""
        if self._is_dom_active():
            self.query_one("#help-health-summary", Label).update(
                literal_content("Live System Health: Checking...")
            )
        self._start_health_check(announce_result=True)

    def _trigger_remediation_action(self, action_id: str) -> None:
        """Dismiss help modal cleanly and open the target remediation modal on the app."""
        method_name = self._REMEDIATION_TUI_METHODS.get(action_id)
        if not method_name:
            return
        app_obj = self._resolve_app_instance()
        action_fn = getattr(app_obj, method_name, None)
        self.announce(f"Opening remediation dialog: {action_id.replace('_', ' ')}.")
        self.dismiss(None)
        if callable(action_fn):
            call_after = getattr(app_obj, "call_after_refresh", None)
            if callable(call_after):
                call_after(action_fn)
            else:
                action_fn()

    @on(Button.Pressed, "#btn-remediate-model-manager")
    def _on_remediate_model_manager(self) -> None:
        """Jump from troubleshooting help to ModelManagerModal."""
        self._trigger_remediation_action("open_model_manager")

    @on(Button.Pressed, "#btn-remediate-settings")
    def _on_remediate_settings(self) -> None:
        """Jump from troubleshooting help to SettingsModal."""
        self._trigger_remediation_action("open_settings")

    @on(Button.Pressed, "#btn-remediate-active-rules")
    def _on_remediate_active_rules(self) -> None:
        """Jump from troubleshooting help to ActiveRuleManagerModal."""
        self._trigger_remediation_action("open_active_rules")

    def _build_online_doc_url(self, target_path: Path, anchor: str) -> str:
        """Build a GitHub docs URL for a bundled Markdown file when available."""
        from app.ui.notifications import TROUBLESHOOTING_URL

        try:
            rel_posix = target_path.relative_to(self._docs_root).as_posix()
        except ValueError:
            return self.help_url
        base_docs_url = TROUBLESHOOTING_URL.rsplit("/", 1)[0]
        url = f"{base_docs_url}/{rel_posix}"
        return f"{url}#{anchor}" if anchor else url

    def _render_current_section(self) -> None:
        """Refresh heading, Markdown viewer, and Back button visibility."""
        from textual.widgets import Markdown

        self.query_one("#modal-title", Heading).update(
            f"Troubleshooting: {self.section_title}"
        )
        self.query_one("#help-markdown", Markdown).update(self.section_markdown)
        btn_back = self.query_one("#btn-back", Button)
        if self._history:
            btn_back.remove_class("hidden")
        else:
            btn_back.add_class("hidden")

    def on_markdown_link_clicked(self, event: Any) -> None:
        """Render bundled docs/ links in place and forward http/https links to app.open_url."""
        if getattr(getattr(event, "markdown", None), "id", None) != "help-markdown":
            return
        event.stop()
        event.prevent_default()
        href = (event.href or "").strip()
        if not href:
            return

        lower_href = href.lower()
        if lower_href.startswith(("http:", "https:")):
            open_url_fn = getattr(self.app, "open_url", None)
            if callable(open_url_fn):
                open_url_fn(href)
            self.announce(f"Opened external documentation link: {href}")
            return

        path_part, _, raw_anchor = href.partition("#")
        anchor = raw_anchor.strip().lower()

        # Reject non-HTTP URI schemes (e.g. file:, mailto:, javascript:)
        if ":" in path_part.split("/", 1)[0]:
            self.announce(f"Blocked unsupported documentation link: {href}")
            return

        if not path_part:
            target_path = self._current_doc_path.resolve()
        else:
            target_path = (self._current_doc_path.parent / path_part).resolve()

        if (
            not target_path.is_relative_to(self._docs_root)
            or not target_path.is_file()
            or target_path.suffix.lower() != ".md"
        ):
            self.announce(f"Blocked documentation link outside bundled guides: {href}")
            return

        next_title, next_md, next_found = extract_troubleshooting_section(
            f"#{anchor}" if anchor else None,
            docs_path=target_path,
        )
        self._history.append(
            (
                self._current_doc_path,
                self.section_title,
                self.section_markdown,
                self.help_url,
                self.section_anchor,
                self.section_found,
            )
        )
        self._current_doc_path = target_path
        self.section_title = next_title
        self.section_markdown = next_md
        self.section_found = next_found
        self.section_anchor = anchor
        self.help_url = self._build_online_doc_url(target_path, anchor)
        self._render_current_section()
        self.announce(f"Opened offline guide: {self.section_title}.")

    @on(Button.Pressed, "#btn-back")
    def action_back(self) -> None:
        """Return to the previously viewed help section."""
        if not self._history:
            return
        (
            self._current_doc_path,
            self.section_title,
            self.section_markdown,
            self.help_url,
            self.section_anchor,
            self.section_found,
        ) = self._history.pop()
        self._render_current_section()
        self.announce(f"Returned to troubleshooting help: {self.section_title}.")

    def _apply_search_query(self, raw_query: str, *, announce: bool = False) -> None:
        """Filter offline troubleshooting topics live and update topic selector and viewer."""
        query = raw_query.strip().lower()
        if self._last_search_query == query:
            if announce:
                self.announce(
                    f"{len(self._filtered_topics)} matching troubleshooting topic(s) found.",
                    priority="polite",
                )
            return
        self._last_search_query = query

        if not query:
            matching = list(self._all_topics)
        else:
            matching = [
                topic for topic in self._all_topics if query in topic.search_text
            ]
        self._filtered_topics = matching

        if self._is_dom_active():
            select_matches = self.query("#help-topic-select")
            if select_matches:
                topic_select = select_matches.first(Select)
                self._syncing_topic_select = True
                try:
                    topic_select.set_options(self._build_topic_options(matching))
                    matching_anchors = {t.anchor for t in matching}
                    if matching:
                        if self.section_anchor in matching_anchors:
                            topic_select.value = self.section_anchor
                        else:
                            first_topic = matching[0]
                            self.section_title = first_topic.title
                            self.section_markdown = first_topic.markdown
                            self.section_anchor = first_topic.anchor
                            self.section_found = True
                            self.help_url = self._build_online_doc_url(
                                self._current_doc_path, first_topic.anchor
                            )
                            topic_select.value = first_topic.anchor
                            self._render_current_section()
                    else:
                        topic_select.value = Select.NULL
                        from textual.widgets import Markdown

                        safe_q = raw_query.strip()
                        self.query_one("#help-markdown", Markdown).update(
                            f"## No Matching Topics\n\n"
                            f"No offline troubleshooting topics matched `{safe_q}`.\n\n"
                            "Clear the search filter to view all topics."
                        )
                finally:
                    self._syncing_topic_select = False

        if announce:
            self.announce(
                f"{len(matching)} matching troubleshooting topic(s) found.",
                priority="polite",
            )

    def _on_watched_search_value(self, value: str) -> None:
        """Update filtered troubleshooting topics synchronously when input value changes."""
        self._apply_search_query(value, announce=False)

    @on(Input.Changed, "#help-search-input")
    def _on_search_changed(self, event: Input.Changed) -> None:
        """Filter troubleshooting topics live as the user types."""
        self._apply_search_query(event.value, announce=True)

    @on(Select.Changed, "#help-topic-select")
    def _on_topic_selected(self, event: Select.Changed) -> None:
        """Switch displayed troubleshooting section when a topic is chosen."""
        if self._syncing_topic_select:
            return
        if event.value == Select.NULL or not isinstance(event.value, str):
            return
        chosen_anchor = event.value.strip().lower()
        if not chosen_anchor or chosen_anchor == self.section_anchor:
            return
        topic = next(
            (t for t in self._all_topics if t.anchor == chosen_anchor),
            None,
        )
        if topic is None:
            return
        self._history.append(
            (
                self._current_doc_path,
                self.section_title,
                self.section_markdown,
                self.help_url,
                self.section_anchor,
                self.section_found,
            )
        )
        self.section_title = topic.title
        self.section_markdown = topic.markdown
        self.section_anchor = topic.anchor
        self.section_found = True
        self.help_url = self._build_online_doc_url(self._current_doc_path, topic.anchor)
        self._render_current_section()
        self.announce(f"Opened troubleshooting topic: {self.section_title}.")

    def action_focus_search(self) -> None:
        """Focus the troubleshooting search input when / is pressed outside a text input."""
        if self._is_character_input_focused():
            return
        self.query_one("#help-search-input", Input).focus()

    @on(Button.Pressed, "#btn-export-diagnostics")
    async def action_export_diagnostics(self) -> str | None:
        """Export scrubbed diagnostic log report with ``0o600`` permissions."""
        if getattr(self, "_diagnostics_export_in_flight", False):
            return None
        self._diagnostics_export_in_flight = True
        try:
            from app.core.diagnostics import export_scrubbed_diagnostics

            app_obj = self._resolve_app_instance()
            settings_obj = getattr(app_obj, "settings", None)
            result = await asyncio.to_thread(
                export_scrubbed_diagnostics,
                settings=settings_obj,
                event_title=f"Troubleshooting: {self.section_title}",
            )
        except OSError as exc:
            err_msg = f"Failed to export diagnostics: {exc}"
            notify(err_msg, type="error")
            self.announce(err_msg, priority="assertive")
            return None
        finally:
            self._diagnostics_export_in_flight = False
        self.last_exported_diagnostics_path = result.output_path
        msg = f"Exported scrubbed diagnostics: {result.output_path}"
        notify(msg, type="positive")
        self.announce(msg)
        return result.output_path

    @on(Button.Pressed, "#btn-shortcuts")
    def action_open_shortcuts(self) -> None:
        """Open keyboard shortcut cheat sheet modal from troubleshooting help."""
        self.announce("Opening keyboard shortcut cheat sheet.")
        self.app.push_screen(ShortcutCheatSheetModal())

    @on(Button.Pressed, "#btn-open-browser")
    def action_open_browser(self) -> None:
        """Open online troubleshooting URL in user's default browser when requested."""
        open_url_fn = getattr(self.app, "open_url", None)
        if callable(open_url_fn) and self.help_url:
            open_url_fn(self.help_url)
        self.announce(f"Opened troubleshooting guide in browser: {self.help_url}")

    @on(Button.Pressed, "#btn-close")
    def action_close(self, from_character: object = False) -> None:
        """Close troubleshooting help modal."""
        if from_character is True and (
            not self._character_shortcuts_enabled()
            or self._is_character_input_focused()
        ):
            return
        self.announce("Closed troubleshooting help dialog.")
        self.dismiss(None)
