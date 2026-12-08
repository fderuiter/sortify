"""Command palette overlay modal screen."""

from dataclasses import dataclass

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import Input, Label, OptionList
from textual.widgets.option_list import Option

from app.ui.heading import Heading
from app.ui.layout import ResponsiveModalScreen
from app.ui.markup_utils import literal_content


@dataclass
class PaletteCommand:
    """Descriptor for a searchable command palette action."""

    id: str
    title: str
    category: str
    shortcut: str = ""
    description: str = ""
    action_name: str = ""


DEFAULT_COMMAND_CATALOG: list[PaletteCommand] = [
    PaletteCommand(
        id="scan_dir",
        title="Scan Active Directory",
        category="Workspace",
        shortcut="Ctrl+S",
        description="Scan current directory and generate sorting plan",
        action_name="action_scan_directory",
    ),
    PaletteCommand(
        id="select_dir",
        title="Choose Working Folder",
        category="Workspace",
        shortcut="Ctrl+B",
        description="Browse and choose directory to sort",
        action_name="action_select_dir",
    ),
    PaletteCommand(
        id="execute_sort",
        title="Execute Sorting Plan",
        category="Workspace",
        shortcut="Ctrl+E",
        description="Execute pending document organization plan",
        action_name="action_execute_sort",
    ),
    PaletteCommand(
        id="sample_corpus",
        title="Generate Sample Dataset",
        category="Workspace",
        shortcut="G",
        description="Generate sample document dataset for testing",
        action_name="action_generate_sample_corpus",
    ),
    PaletteCommand(
        id="open_dropzone",
        title="Open DropZone Overlay",
        category="Workspace",
        shortcut="Ctrl+D",
        description="Batch drag-and-drop triage overlay",
        action_name="action_open_dropzone",
    ),
    PaletteCommand(
        id="open_settings",
        title="Open Settings",
        category="Settings",
        shortcut="Ctrl+O",
        description="Configure application settings and rules",
        action_name="action_open_settings",
    ),
    PaletteCommand(
        id="switch_profile",
        title="Switch Configuration Profile",
        category="Settings",
        shortcut="Ctrl+Alt+P",
        description="Switch or create a named configuration profile without restarting",
        action_name="action_switch_profile",
    ),
    PaletteCommand(
        id="open_active_rules",
        title="Open Active Rule Manager",
        category="Settings",
        shortcut="Ctrl+R",
        description="Inspect, add, edit, toggle, and delete sorting rules and policies",
        action_name="action_open_active_rules",
    ),
    PaletteCommand(
        id="open_template_gallery",
        title="Browse Starter Rule Templates",
        category="Rules",
        shortcut="",
        description="Browse starter rule template gallery and apply template packs",
        action_name="action_open_template_gallery",
    ),
    PaletteCommand(
        id="export_rules",
        title="Export Active Rules",
        category="Rules",
        shortcut="",
        description="Export active keyword rules and policies to disk",
        action_name="action_export_rules",
    ),
    PaletteCommand(
        id="import_rules",
        title="Import External Rules",
        category="Rules",
        shortcut="",
        description="Import external Hazel, DropIt, or TagSpaces rules",
        action_name="action_import_rules",
    ),
    PaletteCommand(
        id="open_model_manager",
        title="Open Model Manager",
        category="Models",
        shortcut="Ctrl+G",
        description="Manage ONNX model downloads and local embeddings",
        action_name="action_open_model_manager",
    ),
    PaletteCommand(
        id="open_wizard",
        title="Open Onboarding Wizard",
        category="Onboarding",
        shortcut="Ctrl+W",
        description="Run initial setup and AI model consent wizard",
        action_name="action_open_wizard",
    ),
    PaletteCommand(
        id="open_cro_forensic",
        title="Open CRO Forensic Ingestion",
        category="Compliance",
        shortcut="",
        description="Multi-study clinical compliance ingestion workflow",
        action_name="action_open_cro_forensic",
    ),
    PaletteCommand(
        id="open_quarantine_vault",
        title="Open Quarantine Vault",
        category="Compliance",
        shortcut="Ctrl+U",
        description="Inspect and release quarantined files",
        action_name="action_open_quarantine_vault",
    ),
    PaletteCommand(
        id="open_audit_report",
        title="Open Audit Report",
        category="Reports",
        shortcut="Ctrl+A",
        description="View SHA-256 post-sort verification report",
        action_name="action_open_audit_report",
    ),
    PaletteCommand(
        id="export_simulation_report",
        title="Export Simulation Report",
        category="Reports",
        shortcut="",
        description="Export dry-run simulation report to HTML or JSON",
        action_name="action_export_simulation_report",
    ),
    PaletteCommand(
        id="open_history",
        title="Open Session History",
        category="History",
        shortcut="Ctrl+Y",
        description="View past sessions, undo sorts, and export audit records",
        action_name="action_open_history",
    ),
    PaletteCommand(
        id="undo_last_sort",
        title="Undo Last Sort",
        category="History",
        shortcut="Ctrl+Z",
        description="Revert the last completed sorting session",
        action_name="action_undo_last_sort",
    ),
    PaletteCommand(
        id="open_extraction_preview",
        title="Preview PDF Extraction",
        category="Tools",
        shortcut="Ctrl+X",
        description="Preview PDF visual text extraction strategy",
        action_name="action_open_extraction_preview",
    ),
    PaletteCommand(
        id="open_selected_file",
        title="Open File Externally",
        category="Tools",
        shortcut="o",
        description="Open focused file or folder in default OS application",
        action_name="action_open_selected_file",
    ),
    PaletteCommand(
        id="reveal_selected_file",
        title="Reveal in File Manager",
        category="Tools",
        shortcut="O",
        description="Reveal focused file or folder in the system file manager",
        action_name="action_reveal_selected_file",
    ),
    PaletteCommand(
        id="focus_search",
        title="Search Plan Tree",
        category="Tools",
        shortcut="Ctrl+F",
        description="Focus interactive plan tree search filter",
        action_name="action_focus_search",
    ),
    PaletteCommand(
        id="invert_selection",
        title="Invert Selection",
        category="Selection",
        shortcut="",
        description="Invert edit selection across visible plan files",
        action_name="action_invert_selection",
    ),
    PaletteCommand(
        id="collapse_all",
        title="Collapse All",
        category="Tree",
        shortcut="",
        description="Collapse all destination folders in the plan tree",
        action_name="action_collapse_all",
    ),
    PaletteCommand(
        id="expand_all",
        title="Expand All",
        category="Tree",
        shortcut="",
        description="Expand all destination folders in the plan tree",
        action_name="action_expand_all",
    ),
    PaletteCommand(
        id="open_cheat_sheet",
        title="Open Shortcut Cheat Sheet",
        category="Help",
        shortcut="? / F1",
        description="View keyboard shortcuts cheat sheet",
        action_name="action_open_cheat_sheet",
    ),
    PaletteCommand(
        id="toggle_daemon",
        title="Toggle Background Daemon",
        category="System",
        shortcut="Ctrl+T / p",
        description="Toggle background watchdog daemon monitoring pause or resume",
        action_name="action_toggle_daemon",
    ),
    PaletteCommand(
        id="quit",
        title="Quit Application",
        category="System",
        shortcut="Ctrl+Q",
        description="Exit Smart AutoSorter AI Pro",
        action_name="action_quit",
    ),
]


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
        self.commands: list[PaletteCommand] = catalog or list(DEFAULT_COMMAND_CATALOG)
        self._filtered_commands: list[PaletteCommand] = list(self.commands)
        self._last_applied_filter_state: tuple[str, int] | None = None

    @staticmethod
    def _build_option_for_command(cmd: PaletteCommand) -> Option:
        """Build a literal-markup Option entry for a PaletteCommand."""
        label = f"[{cmd.category}] {cmd.title}"
        if cmd.shortcut:
            label += f" ({cmd.shortcut})"
        return Option(literal_content(label), id=cmd.id)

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
            yield Label(
                f"{len(self._filtered_commands)} commands available",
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
            status_lbl.update(f"{len(self._filtered_commands)} command(s) available")
        else:
            status_lbl.update("No matching commands found")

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

    def action_cursor_up(self) -> None:
        """Move list selection up."""
        option_list = self.query_one("#palette-list", OptionList)
        if option_list.option_count > 0:
            if option_list.highlighted is None:
                option_list.highlighted = option_list.option_count - 1
            else:
                option_list.highlighted = max(0, option_list.highlighted - 1)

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
