"""Keyboard shortcut cheat sheet and offline troubleshooting help dialogs."""

import re
from pathlib import Path
from typing import ClassVar

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Label, Markdown

from app.core.path_utils import get_base_path
from app.ui.heading import Heading
from app.ui.layout import ModalBox, ResponsiveModalScreen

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

    CHARACTER_TRIGGERED_ACTIONS: ClassVar[frozenset[str]] = frozenset({"close"})

    BINDINGS = [
        Binding("escape", "close(False)", "Close dialog", show=True),
        Binding("question_mark", "close(True)", "Close dialog", show=False),
        Binding("f1", "close(False)", "Close dialog", show=False),
    ]

    MODAL_CSS = """
    .section-title {
        text-style: bold;
        color: $primary-lighten-2;
        margin-top: 1;
        margin-bottom: 0;
    }
    .shortcut-row {
        margin-bottom: 0;
    }
    .button-row {
        min-height: 3;
    }
    Button:focus, Input:focus, Select:focus {
        border: heavy $accent;
        text-style: bold;
    }
    ShortcutCheatSheetModal {
        &.compact .section-title {
            margin-top: 0;
        }
    }
    """

    def compose(self) -> ComposeResult:
        """Compose shortcut cheat sheet modal children."""
        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield Heading(
                    "Keyboard Shortcuts Cheat Sheet [? / F1]",
                    level=1,
                    classes="modal-title",
                    id="modal-title",
                )

                yield Heading(
                    "Navigation & Tree Controls:", level=2, classes="section-title"
                )
                yield Label(
                    "  j / k       - Move selection down / up (Vim motions)",
                    classes="shortcut-row",
                )
                yield Label(
                    "  h / l       - Collapse / expand folder or go to parent/child",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+L      - Lock / unlock focused, folder, or selected files",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+R      - Open active rule manager", classes="shortcut-row"
                )
                yield Label(
                    "  F2          - Rename focused node or batch-rename selected files",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+N      - Create new target folder", classes="shortcut-row"
                )
                yield Label(
                    "  + / -       - Rate classification quality (+ / -) on file or folder",
                    classes="shortcut-row",
                )
                yield Label(
                    "  o           - Open focused file or folder in default OS app",
                    classes="shortcut-row",
                )
                yield Label(
                    "  O / Shift+O - Reveal focused file or folder in system file manager",
                    classes="shortcut-row",
                )

                yield Heading(
                    "Selection & Plan Inclusion:", level=2, classes="section-title"
                )
                yield Label(
                    "  Space       - Select / deselect file, folder, or visual range",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Shift+↑ / ↓ - Extend selection across adjacent tree rows",
                    classes="shortcut-row",
                )
                yield Label(
                    "  a           - Select or deselect all visible files",
                    classes="shortcut-row",
                )
                yield Label(
                    "  v           - Toggle visual range selection (j / k / ↑ / ↓)",
                    classes="shortcut-row",
                )
                yield Label(
                    "  x / i       - Exclude / include selected or focused files",
                    classes="shortcut-row",
                )
                yield Label(
                    "  r           - Reassign selected or focused files to a folder",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+F      - Search plan tree (badges, status:, route:, ext:, !, |)",
                    classes="shortcut-row",
                )

                yield Heading(
                    "Application Operations:", level=2, classes="section-title"
                )
                yield Label(
                    "  Ctrl+S      - Scan directory and generate plan",
                    classes="shortcut-row",
                )
                yield Label(
                    "  d / Shift+D - Scan nested subfolders (Max Scan Depth 5)",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+Y      - Session history & audit log export",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+U      - Open Quarantine Vault dialog",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+E      - Execute sorting plan", classes="shortcut-row"
                )
                yield Label(
                    "  Ctrl+Z      - Undo last sorting session", classes="shortcut-row"
                )
                yield Label(
                    "  Ctrl+B      - Choose the folder to sort",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+O      - Open application settings", classes="shortcut-row"
                )
                yield Label(
                    "  Ctrl+Alt+P  - Switch or create a configuration profile",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+G      - Open AI Model Manager dialog",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+W      - Open model onboarding wizard",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+X      - Extraction Preview (documents, spreadsheets, images, audio)",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+D      - Open DropZone to sort dropped files",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+T / p  - Toggle background daemon pause / resume",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+A      - Open the audit report of the last run",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+K      - Open command palette overlay",
                    classes="shortcut-row",
                )
                yield Label(
                    "  g / Shift+G - Create a sample dataset to try sorting on",
                    classes="shortcut-row",
                )

                yield Heading("Help & System:", level=2, classes="section-title")
                yield Label(
                    "  ? / F1      - Open contextual help or shortcut cheat sheet",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+Alt+K  - Toggle single-character keyboard shortcuts",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Escape      - Close modal dialog", classes="shortcut-row"
                )
                yield Label("  Ctrl+Q      - Quit application", classes="shortcut-row")

                yield Heading("Active Rule Manager:", level=2, classes="section-title")
                yield Label("  Space       - Toggle Rule", classes="shortcut-row")
                yield Label("  Enter       - Edit Rule", classes="shortcut-row")
                yield Label("  Delete      - Delete Rule", classes="shortcut-row")
                yield Label("  Ctrl+I / i  - Import Rules", classes="shortcut-row")
                yield Label("  Ctrl+E / e  - Export Rules", classes="shortcut-row")
                yield Label("  Ctrl+B / b  - Browse Templates", classes="shortcut-row")

                yield Heading("Audit Report:", level=2, classes="section-title")
                yield Label(
                    "  Ctrl+R      - Retry Selected Failed Item",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+T      - Retry All Failed Items",
                    classes="shortcut-row",
                )
                yield Label(
                    "  Ctrl+J      - Export JSON Report", classes="shortcut-row"
                )

                yield Heading("Command Palette:", level=2, classes="section-title")
                yield Label("  UP          - Move selection up", classes="shortcut-row")
                yield Label(
                    "  Down        - Move selection down", classes="shortcut-row"
                )

                yield Heading("Quarantine Vault:", level=2, classes="section-title")
                yield Label("  r           - Release file", classes="shortcut-row")
                yield Label("  d           - Dismiss item", classes="shortcut-row")
                yield Label("  i           - Re-inspect item", classes="shortcut-row")
                yield Label("  Ctrl+R      - Refresh vault", classes="shortcut-row")

                yield Heading("Rename:", level=2, classes="section-title")
                yield Label("  Alt+R       - Reset to Original", classes="shortcut-row")

                yield Heading("Rollback Confirm:", level=2, classes="section-title")
                yield Label("  Space       - Toggle selection", classes="shortcut-row")

            with Horizontal(classes="button-row"):
                btn_close = Button("Close", id="btn-close", variant="primary")
                btn_close.tooltip = "Close keyboard shortcut cheat sheet modal dialog"
                yield btn_close

    def on_mount(self) -> None:
        """Focus close button on mount and emit screen reader announcement."""
        super().on_mount()
        self.query_one("#btn-close", Button).focus()
        self.announce("Opened keyboard shortcut cheat sheet dialog.")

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
        self.query_one("#modal-title", Heading).update(
            f"Troubleshooting: {self.section_title}"
        )
        self.query_one("#help-markdown", Markdown).update(self.section_markdown)
        btn_back = self.query_one("#btn-back", Button)
        if self._history:
            btn_back.remove_class("hidden")
        else:
            btn_back.add_class("hidden")

    @on(Markdown.LinkClicked, "#help-markdown")
    def on_help_markdown_link_clicked(self, event: Markdown.LinkClicked) -> None:
        """Render bundled docs/ links in place and forward http/https links to app.open_url."""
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
