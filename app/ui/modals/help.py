"""Keyboard shortcut cheat sheet and offline troubleshooting help dialogs."""

import re
from pathlib import Path
from typing import Any, ClassVar

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Input, Label

from app.core.path_utils import get_base_path
from app.ui.command_registry import CheatSheetEntry, build_cheat_sheet_sections
from app.ui.heading import Heading
from app.ui.layout import ModalBox, ResponsiveModalScreen
from app.ui.markup_utils import literal_content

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
        "- Run `smart-autosorter --help` or `smart-autosorter undo --list` for CLI recovery options.\n"
        "- Select **Open in Browser** below if you want to view the online guide."
    )
    return title, body, False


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

    CHARACTER_TRIGGERED_ACTIONS: ClassVar[frozenset[str]] = frozenset({"close"})

    BINDINGS = [
        Binding("escape", "close(False)", "Close dialog", show=True),
        Binding("question_mark", "close(True)", "Close dialog", show=False),
        Binding("f1", "close(False)", "Close dialog", show=False),
    ]

    MODAL_CSS = """
    .modal-box {
        max-width: 84;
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
    Button:focus {
        border: heavy $accent;
        text-style: bold;
    }
    TroubleshootingHelpModal {
        background: rgba(0, 0, 0, 0.65);
        &.compact .modal-box, &.narrow .modal-box {
            max-height: 96%;
        }
        &.narrow .button-row {
            layout: grid;
            grid-size: 2;
            grid-columns: 1fr 1fr;
            grid-gutter: 0 1;
            height: auto;
        }
        &.narrow .button-row Button {
            width: 100%;
            min-width: 0;
            margin-left: 0;
            padding: 0 1;
        }
    }
    """

    def __init__(
        self,
        help_url: str | None = None,
        docs_path: Path | str | None = None,
        anchor: str | None = None,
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

    def compose(self) -> ComposeResult:
        """Compose local troubleshooting section viewer and navigation controls."""
        with ModalBox(classes="modal-box"):
            yield Heading(
                f"Troubleshooting: {self.section_title}",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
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
        """Focus close button on mount and emit screen reader announcement."""
        super().on_mount()
        self.query_one("#btn-close", Button).focus()
        self.announce(f"Opened troubleshooting help: {self.section_title}.")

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
