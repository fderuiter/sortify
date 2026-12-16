"""Command palette overlay modal screen."""

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Input, Label, OptionList
from textual.widgets.option_list import Option

from smart_autosorter.ui.command_registry import (
    PaletteCommand,
    build_default_palette_catalog,
    build_palette_commands,
)
from smart_autosorter.ui.heading import Heading
from smart_autosorter.ui.layout import ResponsiveModalScreen
from smart_autosorter.ui.markup_utils import literal_content

DEFAULT_COMMAND_CATALOG: list[PaletteCommand] = build_default_palette_catalog()


class CommandPaletteModal(ResponsiveModalScreen[PaletteCommand | None]):
    """Modal screen presenting a searchable command palette overlay."""

    BINDINGS = [
        Binding("escape", "cancel", "Close palette", show=True),
        Binding("up", "cursor_up", "Move selection up", show=False),
        Binding("down", "cursor_down", "Move selection down", show=False),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .palette-box {
        width: 80%;
        max-width: 76;
        min-width: 40;
        max-height: 85%;
    }
    .palette-input {
        margin-bottom: 1;
    }
    .palette-list {
        height: 12;
        max-height: 16;
        border: solid $secondary;
        background: $surface;
    }
    .palette-preview {
        margin-top: 1;
        padding: 0 1;
        width: 100%;
        color: $text;
        background: $surface-darken-1;
        border-top: solid $primary-darken-2;
    }
    .palette-status {
        margin-top: 1;
        color: $text-muted;
        text-style: italic;
    }
    CommandPaletteModal {
        background: rgba(0, 0, 0, 0.65);
        &.compact .palette-box, &.narrow .palette-box {
            padding: 0 1;
            width: 96%;
            max-height: 96%;
        }
        &.compact .palette-input {
            margin-bottom: 0;
        }
        &.compact .palette-preview {
            margin-top: 0;
        }
        &.compact .palette-status {
            margin-top: 0;
        }
    }
    """

    def __init__(
        self,
        catalog: list[PaletteCommand] | None = None,
        name: str | None = None,
        id: str | None = None,
        classes: str | None = None,
    ) -> None:
        super().__init__(name=name, id=id, classes=classes)
        self.commands: list[PaletteCommand] = (
            list(catalog) if catalog is not None else build_palette_commands()
        )
        self._filtered_commands: list[PaletteCommand] = list(self.commands)
        self._last_applied_filter_state: tuple[str, int] | None = None

    @staticmethod
    def _build_option_for_command(cmd: PaletteCommand) -> Option:
        """Build a literal-markup Option entry for a PaletteCommand."""
        label = f"[{cmd.category}] {cmd.title}"
        if cmd.shortcut:
            label += f" ({cmd.shortcut})"
        return Option(literal_content(label), id=cmd.id)

    @staticmethod
    def _format_preview_text(cmd: PaletteCommand | None) -> str:
        """Format the inline description preview footer for a command."""
        if cmd is None:
            return "No command selected"
        if cmd.shortcut:
            return f"{cmd.description}  [{cmd.shortcut}]"
        return cmd.description

    def _update_preview_for_index(self, index: int | None) -> None:
        """Update #palette-preview label for the currently highlighted option index."""
        preview_matches = self.query("#palette-preview")
        if not preview_matches:
            return
        preview_lbl = preview_matches.first(Label)
        if index is not None and 0 <= index < len(self._filtered_commands):
            cmd: PaletteCommand | None = self._filtered_commands[index]
        else:
            cmd = None
        preview_lbl.update(literal_content(self._format_preview_text(cmd)))

    def compose(self) -> ComposeResult:
        """Compose modal layout widgets."""
        with Vertical(classes="palette-box modal-box"):
            yield Heading(
                "Command Palette Overlay [Ctrl+K]",
                level=1,
                classes="palette-title modal-title",
            )
            inp = Input(
                placeholder="Type a command or search actions...",
                id="palette-input",
                classes="palette-input",
            )
            self.watch(inp, "value", self._on_watched_input_value, init=False)
            yield inp
            option_list = OptionList(
                *(
                    self._build_option_for_command(cmd)
                    for cmd in self._filtered_commands
                ),
                id="palette-list",
                classes="palette-list",
            )
            if self._filtered_commands:
                option_list.highlighted = 0
            yield option_list
            initial_cmd = (
                self._filtered_commands[0] if self._filtered_commands else None
            )
            yield Label(
                literal_content(self._format_preview_text(initial_cmd)),
                id="palette-preview",
                classes="palette-preview",
            )
            yield Label(
                f"{len(self._filtered_commands)} commands available · Enter to run · Esc to close",
                id="palette-status",
                classes="palette-status",
            )

    def on_mount(self) -> None:
        """Initialize palette list, focus search input, and emit screen reader announcement."""
        super().on_mount()
        inp = self.query_one("#palette-input", Input)
        self._apply_filter_query(inp.value, announce=False, force=True)
        inp.focus()
        self.announce(
            "Opened command palette overlay dialog. Type to search actions.",
            priority="polite",
        )

    def _populate_option_list(self) -> None:
        """Populate OptionList with filtered command items."""
        option_list = self.query_one("#palette-list", OptionList)
        option_list.clear_options()
        for cmd in self._filtered_commands:
            option_list.add_option(self._build_option_for_command(cmd))

        status_lbl = self.query_one("#palette-status", Label)
        if self._filtered_commands:
            option_list.highlighted = 0
            status_lbl.update(
                f"{len(self._filtered_commands)} command(s) available · Enter to run · Esc to close"
            )
            self._update_preview_for_index(0)
        else:
            status_lbl.update("No matching commands found")
            self._update_preview_for_index(None)

    def _apply_filter_query(
        self,
        raw_query: str,
        *,
        announce: bool = True,
        force: bool = False,
    ) -> None:
        """Filter command list for raw_query if state changed or forced."""
        query = raw_query.strip().lower()
        state = (query, len(self.commands))
        if force or self._last_applied_filter_state != state:
            if not query:
                self._filtered_commands = list(self.commands)
            else:
                self._filtered_commands = [
                    cmd
                    for cmd in self.commands
                    if query in cmd.title.lower()
                    or query in cmd.category.lower()
                    or query in cmd.description.lower()
                    or query in cmd.shortcut.lower()
                ]
            self._populate_option_list()
            self._last_applied_filter_state = state
        if announce:
            self.announce(
                f"{len(self._filtered_commands)} matching command(s) found.",
                priority="polite",
            )

    def _on_watched_input_value(self, value: str) -> None:
        """Update filtered options synchronously when #palette-input value mutates."""
        if self.query("#palette-list") and self.query("#palette-status"):
            self._apply_filter_query(value, announce=False)

    @on(Input.Changed, "#palette-input")
    def _on_input_changed(self, event: Input.Changed) -> None:
        """Filter command list in real time as query text changes."""
        self._apply_filter_query(event.value, announce=True)

    @on(OptionList.OptionHighlighted, "#palette-list")
    def _on_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        """Update inline description preview when highlight changes."""
        self._update_preview_for_index(event.option_index)

    def action_cursor_up(self) -> None:
        """Move list selection up."""
        option_list = self.query_one("#palette-list", OptionList)
        if option_list.option_count > 0:
            if option_list.highlighted is None:
                option_list.highlighted = option_list.option_count - 1
            else:
                option_list.highlighted = max(0, option_list.highlighted - 1)
            self._update_preview_for_index(option_list.highlighted)

    def action_cursor_down(self) -> None:
        """Move list selection down."""
        option_list = self.query_one("#palette-list", OptionList)
        if option_list.option_count > 0:
            if option_list.highlighted is None:
                option_list.highlighted = 0
            else:
                option_list.highlighted = min(
                    option_list.option_count - 1, option_list.highlighted + 1
                )
            self._update_preview_for_index(option_list.highlighted)

    @on(Input.Submitted, "#palette-input")
    def _on_input_submitted(self, event: Input.Submitted) -> None:
        """Execute currently highlighted command when Enter is pressed in input field."""
        option_list = self.query_one("#palette-list", OptionList)
        highlighted = option_list.highlighted
        if highlighted is not None and 0 <= highlighted < len(self._filtered_commands):
            self._execute_command(self._filtered_commands[highlighted])

    @on(OptionList.OptionSelected, "#palette-list")
    def _on_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Execute selected command when an OptionList item is clicked or selected."""
        opt_id = event.option.id
        for cmd in self._filtered_commands:
            if cmd.id == opt_id:
                self._execute_command(cmd)
                break

    def _execute_command(self, cmd: PaletteCommand) -> None:
        """Announce action execution and dismiss modal with selected command payload."""
        self.announce(f"Executing action: {cmd.title}", priority="polite")
        self.dismiss(cmd)

    def action_cancel(self) -> None:
        """Close command palette without executing any action."""
        self.announce("Closed command palette overlay dialog.", priority="polite")
        self.dismiss(None)
