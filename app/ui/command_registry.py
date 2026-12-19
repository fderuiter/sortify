"""Shared TUI command registry for bindings, command palette, and shortcut cheat sheet."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from textual.binding import Binding, BindingType

_SPECIAL_KEY_LABELS: dict[str, str] = {
    "space": "Space",
    "escape": "Escape",
    "enter": "Enter",
    "delete": "Delete",
    "backspace": "Backspace",
    "tab": "Tab",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "question_mark": "?",
    "slash": "/",
    "plus": "+",
    "minus": "-",
}

_MODAL_IGNORED_ACTIONS: frozenset[str] = frozenset(
    {"cancel", "close", "open_help_overlay"}
)


def format_binding_key(key: str) -> str:
    """Format a Textual key specification into a human-readable shortcut label."""
    if not key:
        return ""
    lower = key.lower()
    if lower in _SPECIAL_KEY_LABELS:
        return _SPECIAL_KEY_LABELS[lower]
    if "+" in key:
        parts = key.split("+")
        formatted_parts: list[str] = []
        for idx, part in enumerate(parts):
            part_lower = part.lower()
            if part_lower in ("ctrl", "alt", "shift", "meta"):
                formatted_parts.append(part_lower.capitalize())
            elif part_lower in _SPECIAL_KEY_LABELS:
                formatted_parts.append(_SPECIAL_KEY_LABELS[part_lower])
            elif part_lower.startswith("f") and part_lower[1:].isdigit():
                formatted_parts.append(part_lower.upper())
            elif len(part) == 1 and idx == len(parts) - 1:
                formatted_parts.append(part.upper())
            else:
                formatted_parts.append(part.capitalize())
        return "+".join(formatted_parts)
    if lower.startswith("f") and lower[1:].isdigit():
        return lower.upper()
    return key


def action_base_name(action: str) -> str:
    """Return the bare action identifier without Textual argument syntax."""
    return action.split("(", 1)[0].strip()


@dataclass(frozen=True)
class KeyBindingSpec:
    """Declarative specification for a single Textual keybinding."""

    key: str
    action: str
    description: str
    show: bool = False
    priority: bool = False
    compact_description: str | None = None

    def to_binding(self) -> Binding:
        """Convert this specification into a Textual ``Binding``."""
        return Binding(
            self.key,
            self.action,
            self.description,
            show=self.show,
            priority=self.priority,
        )


@dataclass
class PaletteCommand:
    """Descriptor for a searchable command palette action."""

    id: str
    title: str
    category: str
    shortcut: str = ""
    description: str = ""
    action_name: str = ""
    action_args: tuple[Any, ...] = ()
    action_kwargs: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CommandSpec:
    """Single source of truth describing a TUI command across all UI surfaces."""

    id: str
    title: str
    category: str
    description: str
    action_name: str
    bindings: tuple[KeyBindingSpec, ...] = ()
    shortcut_display: str = ""
    action_args: tuple[Any, ...] = ()
    action_kwargs: tuple[tuple[str, Any], ...] = ()
    cheat_sheet_section: str | None = None
    cheat_sheet_description: str = ""
    show_in_palette: bool = True
    is_available: Callable[[Any], bool] | None = None

    @property
    def shortcut(self) -> str:
        """Return the formatted shortcut string for display in palette and cheat sheet."""
        if self.shortcut_display:
            return self.shortcut_display
        if not self.bindings:
            return ""
        seen: list[str] = []
        for spec in self.bindings:
            label = format_binding_key(spec.key)
            if label and label not in seen:
                seen.append(label)
        return " / ".join(seen)

    def to_palette_command(self) -> PaletteCommand:
        """Project this command spec into a ``PaletteCommand``."""
        return PaletteCommand(
            id=self.id,
            title=self.title,
            category=self.category,
            shortcut=self.shortcut,
            description=self.description,
            action_name=self.action_name,
            action_args=self.action_args,
            action_kwargs=dict(self.action_kwargs),
        )


@dataclass(frozen=True)
class CheatSheetEntry:
    """Single rendered shortcut row inside ``ShortcutCheatSheetModal``."""

    shortcut: str
    description: str
    section: str


def _is_cro_forensic_available(app: Any = None) -> bool:
    """Return True when the clinical compliance CRO Forensic TUI view is registered."""
    from app.core.plugin_registry import PluginRegistry

    reg = PluginRegistry.get_instance()
    settings = getattr(app, "settings", None) if app is not None else None
    reg.load_plugins_from_settings(settings)
    return reg.get_tui_view("cro_forensic") is not None


COMMAND_REGISTRY: tuple[CommandSpec, ...] = (
    # --- Workspace ---
    CommandSpec(
        id="scan_dir",
        title="Scan Active Directory",
        category="Workspace",
        description="Scan current directory and generate sorting plan",
        action_name="action_scan_directory",
        bindings=(KeyBindingSpec("ctrl+s", "scan_directory", "Scan", show=True),),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Scan directory and generate plan",
    ),
    CommandSpec(
        id="select_dir",
        title="Choose Working Folder",
        category="Workspace",
        description="Browse and choose directory to sort",
        action_name="action_select_dir",
        bindings=(
            KeyBindingSpec(
                "ctrl+b",
                "select_dir",
                "Browse Dir",
                show=True,
                compact_description="Dir",
            ),
        ),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Choose the folder to sort",
    ),
    CommandSpec(
        id="execute_sort",
        title="Execute Sorting Plan",
        category="Workspace",
        description="Execute pending document organization plan",
        action_name="action_execute_sort",
        bindings=(
            KeyBindingSpec(
                "ctrl+e",
                "execute_sort",
                "Execute Plan",
                show=True,
                compact_description="Run",
            ),
        ),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Execute sorting plan",
    ),
    CommandSpec(
        id="sample_corpus",
        title="Generate Sample Dataset",
        category="Workspace",
        description="Open interactive Sample Playground to try sorting on sample files",
        action_name="action_generate_sample_corpus",
        bindings=(
            KeyBindingSpec(
                "g", "generate_sample_corpus(True)", "Sample Dataset", show=False
            ),
            KeyBindingSpec(
                "G", "generate_sample_corpus(True)", "Sample Dataset", show=False
            ),
            KeyBindingSpec(
                "shift+g", "generate_sample_corpus(True)", "Sample Dataset", show=False
            ),
        ),
        shortcut_display="g / Shift+G",
        action_kwargs=(("open_modal", True),),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Create a sample dataset to try sorting on",
    ),
    CommandSpec(
        id="scan_subfolders",
        title="Scan Nested Subfolders",
        category="Workspace",
        description="Scan nested subfolders recursively (Max Scan Depth 5)",
        action_name="action_scan_subfolders",
        bindings=(
            KeyBindingSpec("d", "scan_subfolders(True)", "Scan Subfolders", show=False),
            KeyBindingSpec("D", "scan_subfolders(True)", "Scan Subfolders", show=False),
        ),
        shortcut_display="d / Shift+D",
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Scan nested subfolders (Max Scan Depth 5)",
    ),
    CommandSpec(
        id="open_dropzone",
        title="Open DropZone Overlay",
        category="Workspace",
        description="Batch drag-and-drop triage overlay",
        action_name="action_open_dropzone",
        bindings=(KeyBindingSpec("ctrl+d", "open_dropzone", "DropZone", show=False),),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Open DropZone to sort dropped files",
    ),
    # --- Settings ---
    CommandSpec(
        id="open_settings",
        title="Open Settings",
        category="Settings",
        description="Configure application settings and rules",
        action_name="action_open_settings",
        bindings=(KeyBindingSpec("ctrl+o", "open_settings", "Settings", show=False),),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Open application settings",
    ),
    CommandSpec(
        id="switch_profile",
        title="Switch Configuration Profile",
        category="Settings",
        description="Switch or create a named configuration profile without restarting",
        action_name="action_switch_profile",
        bindings=(
            KeyBindingSpec(
                "ctrl+alt+p", "switch_profile", "Switch Profile", show=False
            ),
        ),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Switch or create a configuration profile",
    ),
    CommandSpec(
        id="open_active_rules",
        title="Open Active Rule Manager",
        category="Settings",
        description="Inspect, add, edit, toggle, and delete sorting rules and policies",
        action_name="action_open_active_rules",
        bindings=(
            KeyBindingSpec("ctrl+r", "open_active_rules", "Rule Manager", show=False),
        ),
        cheat_sheet_section="Navigation & Tree Controls",
        cheat_sheet_description="Open active rule manager",
    ),
    CommandSpec(
        id="explain_focused_file",
        title="Explain Focused File Routing",
        category="Rules",
        description="Run an offline routing explanation for the focused plan file inline",
        action_name="action_explain_focused_file",
        bindings=(
            KeyBindingSpec(
                "e", "explain_focused_file(True)", "Explain Routing", show=False
            ),
        ),
        cheat_sheet_section="Navigation & Tree Controls",
        cheat_sheet_description="Explain routing trace for focused file",
    ),
    # --- Rules ---
    CommandSpec(
        id="open_template_gallery",
        title="Browse Starter Rule Templates",
        category="Rules",
        description="Browse starter rule template gallery and apply template packs",
        action_name="action_open_template_gallery",
    ),
    CommandSpec(
        id="export_rules",
        title="Export Active Rules",
        category="Rules",
        description="Export active keyword rules and policies to disk",
        action_name="action_export_rules",
    ),
    CommandSpec(
        id="import_rules",
        title="Import External Rules",
        category="Rules",
        description="Import external Hazel, DropIt, or TagSpaces rules",
        action_name="action_import_rules",
    ),
    # --- Models ---
    CommandSpec(
        id="open_model_manager",
        title="Open Model Manager",
        category="Models",
        description="Manage ONNX model downloads and local embeddings",
        action_name="action_open_model_manager",
        bindings=(
            KeyBindingSpec("ctrl+g", "open_model_manager", "Model Manager", show=False),
        ),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Open AI Model Manager dialog",
    ),
    # --- Onboarding ---
    CommandSpec(
        id="open_wizard",
        title="Open Onboarding Wizard",
        category="Onboarding",
        description="Run initial setup and AI model consent wizard",
        action_name="action_open_wizard",
        bindings=(KeyBindingSpec("ctrl+w", "open_wizard", "Wizard", show=False),),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Open model onboarding wizard",
    ),
    # --- Compliance ---
    CommandSpec(
        id="open_cro_forensic",
        title="Open CRO Forensic Ingestion",
        category="Compliance",
        description="Multi-study clinical compliance ingestion workflow",
        action_name="action_open_cro_forensic",
        is_available=_is_cro_forensic_available,
    ),
    CommandSpec(
        id="open_quarantine_vault",
        title="Open Quarantine Vault",
        category="Compliance",
        description="Inspect and release quarantined files",
        action_name="action_open_quarantine_vault",
        bindings=(
            KeyBindingSpec("ctrl+u", "open_quarantine_vault", "Vault", show=True),
        ),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Open Quarantine Vault dialog",
    ),
    CommandSpec(
        id="open_review_queue",
        title="Open Review Queue",
        category="Organization",
        description="Inspect and resolve held ambiguous files",
        action_name="action_open_review_queue",
        bindings=(
            KeyBindingSpec("ctrl+y", "open_review_queue", "Review Queue", show=False),
        ),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Open Review Queue modal for held ambiguous files",
    ),
    # --- Reports ---
    CommandSpec(
        id="open_audit_report",
        title="Open Audit Report",
        category="Reports",
        description="View SHA-256 post-sort verification report",
        action_name="action_open_audit_report",
        bindings=(
            KeyBindingSpec("ctrl+a", "open_audit_report", "Audit Report", show=False),
        ),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Open the audit report of the last run",
    ),
    CommandSpec(
        id="export_simulation_report",
        title="Export Simulation Report",
        category="Reports",
        description="Export dry-run simulation report to HTML or JSON",
        action_name="action_export_simulation_report",
    ),
    # --- History ---
    CommandSpec(
        id="open_history",
        title="Open Session History",
        category="History",
        description="View past sessions, undo sorts, and export audit records",
        action_name="action_open_history",
        bindings=(
            KeyBindingSpec("ctrl+y", "open_history", "History View", show=False),
        ),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Session history & audit log export",
    ),
    CommandSpec(
        id="undo_plan_edit",
        title="Undo Plan Edit",
        category="History",
        description="Undo the most recent staged plan edit without moving files on disk",
        action_name="action_undo_plan_edit",
        shortcut_display="Ctrl+Z",
        cheat_sheet_section="Navigation & Tree Controls",
        cheat_sheet_description="Undo latest staged plan edit (Ctrl+Z when staged edits exist)",
    ),
    CommandSpec(
        id="redo_plan_edit",
        title="Redo Plan Edit",
        category="History",
        description="Redo the most recently undone staged plan edit",
        action_name="action_redo_plan_edit",
        bindings=(
            KeyBindingSpec(
                "ctrl+shift+z", "redo_plan_edit", "Redo Plan Edit", show=False
            ),
            KeyBindingSpec(
                "ctrl+alt+z", "redo_plan_edit", "Redo Plan Edit", show=False
            ),
        ),
        cheat_sheet_section="Navigation & Tree Controls",
        cheat_sheet_description="Redo most recently undone staged plan edit",
    ),
    CommandSpec(
        id="reset_plan_edits",
        title="Reset Plan Edits",
        category="History",
        description="Discard all staged plan edits and reload a clean scanned plan",
        action_name="action_reset_plan_edits",
        bindings=(
            KeyBindingSpec(
                "ctrl+alt+r", "reset_plan_edits", "Reset Plan Edits", show=False
            ),
        ),
        cheat_sheet_section="Navigation & Tree Controls",
        cheat_sheet_description="Discard all staged plan edits and reload a clean scan",
    ),
    CommandSpec(
        id="undo_last_sort",
        title="Undo Last Sort",
        category="History",
        description="Revert the last completed sorting session",
        action_name="action_undo_last_sort",
        bindings=(
            KeyBindingSpec(
                "ctrl+z",
                "undo_last_sort",
                "Undo Sort",
                show=True,
                compact_description="Undo",
            ),
        ),
        action_kwargs=(("force_disk_rollback", True),),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Undo staged plan edit (or last completed disk sort when none staged)",
    ),
    # --- Navigation & Plan Editing ---
    CommandSpec(
        id="rename_node",
        title="Rename Node",
        category="Navigation",
        description="Rename focused node or batch-rename selected files",
        action_name="action_rename_node",
        bindings=(KeyBindingSpec("f2", "rename_node", "Rename Node", show=False),),
        cheat_sheet_section="Navigation & Tree Controls",
        cheat_sheet_description="Rename focused node or batch-rename selected files",
    ),
    CommandSpec(
        id="new_folder",
        title="Create New Target Folder",
        category="Navigation",
        description="Create a new target destination folder in the sorting plan",
        action_name="action_new_folder",
        bindings=(KeyBindingSpec("ctrl+n", "new_folder", "New Folder", show=False),),
        cheat_sheet_section="Navigation & Tree Controls",
        cheat_sheet_description="Create new target folder",
    ),
    CommandSpec(
        id="toggle_lock",
        title="Lock / Unlock Selection",
        category="Navigation",
        description="Lock or unlock focused, folder, or selected files against edits",
        action_name="action_toggle_lock",
        bindings=(KeyBindingSpec("ctrl+l", "toggle_lock", "Lock/Unlock", show=False),),
        cheat_sheet_section="Navigation & Tree Controls",
        cheat_sheet_description="Lock / unlock focused, folder, or selected files",
    ),
    CommandSpec(
        id="rate_positive",
        title="Rate Classification Positive (+)",
        category="Navigation",
        description="Rate classification quality positively (+) on file or folder",
        action_name="action_rate_positive",
        bindings=(KeyBindingSpec("plus", "rate_positive", "Rating (+)", show=False),),
        cheat_sheet_section="Navigation & Tree Controls",
        cheat_sheet_description="Rate classification quality (+) on file or folder",
    ),
    CommandSpec(
        id="rate_negative",
        title="Rate Classification Negative (-)",
        category="Navigation",
        description="Rate classification quality negatively (-) on file or folder",
        action_name="action_rate_negative",
        bindings=(KeyBindingSpec("minus", "rate_negative", "Rating (-)", show=False),),
        cheat_sheet_section="Navigation & Tree Controls",
        cheat_sheet_description="Rate classification quality (-) on file or folder",
    ),
    # --- Tools ---
    CommandSpec(
        id="open_extraction_preview",
        title="Preview PDF Extraction",
        category="Tools",
        description="Preview extraction strategy for documents, spreadsheets, images, and audio",
        action_name="action_open_extraction_preview",
        bindings=(
            KeyBindingSpec(
                "ctrl+x",
                "open_extraction_preview",
                "Extraction Preview",
                show=False,
            ),
        ),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Extraction Preview (documents, spreadsheets, images, audio)",
    ),
    CommandSpec(
        id="open_selected_file",
        title="Open File Externally",
        category="Tools",
        description="Open focused file or folder in default OS application",
        action_name="action_open_selected_file",
        bindings=(
            KeyBindingSpec("o", "open_selected_file(True)", "Open File", show=False),
        ),
        cheat_sheet_section="Navigation & Tree Controls",
        cheat_sheet_description="Open focused file or folder in default OS app",
    ),
    CommandSpec(
        id="reveal_selected_file",
        title="Reveal in File Manager",
        category="Tools",
        description="Reveal focused file or folder in the system file manager",
        action_name="action_reveal_selected_file",
        bindings=(
            KeyBindingSpec(
                "O",
                "reveal_selected_file(True)",
                "Reveal in File Manager",
                show=False,
            ),
            KeyBindingSpec(
                "shift+o",
                "reveal_selected_file(True)",
                "Reveal in File Manager",
                show=False,
            ),
        ),
        shortcut_display="O / Shift+O",
        cheat_sheet_section="Navigation & Tree Controls",
        cheat_sheet_description="Reveal focused file or folder in system file manager",
    ),
    CommandSpec(
        id="focus_search",
        title="Search Plan Tree",
        category="Tools",
        description="Focus interactive plan tree search filter",
        action_name="action_focus_search",
        bindings=(
            KeyBindingSpec(
                "ctrl+f",
                "focus_search",
                "Search Tree",
                show=True,
                compact_description="Find",
            ),
        ),
        cheat_sheet_section="Selection & Plan Inclusion",
        cheat_sheet_description="Search plan tree (badges, status:, route:, ext:, !, |)",
    ),
    # --- Selection ---
    CommandSpec(
        id="toggle_selection",
        title="Toggle File / Folder Selection",
        category="Selection",
        description="Select or deselect the focused file, folder, or visual range",
        action_name="action_toggle_selection",
        bindings=(
            KeyBindingSpec(
                "space",
                "toggle_selection",
                "Toggle Selection",
                show=True,
                compact_description="Select",
            ),
        ),
        cheat_sheet_section="Selection & Plan Inclusion",
        cheat_sheet_description="Select / deselect file, folder, or visual range",
    ),
    CommandSpec(
        id="toggle_select_all",
        title="Select / Deselect All Visible Files",
        category="Selection",
        description="Select or deselect all visible files in the plan tree",
        action_name="action_toggle_select_all",
        bindings=(
            KeyBindingSpec("a", "toggle_select_all", "Select/Deselect All", show=False),
        ),
        cheat_sheet_section="Selection & Plan Inclusion",
        cheat_sheet_description="Select or deselect all visible files",
    ),
    CommandSpec(
        id="visual_range_select",
        title="Toggle Visual Range Selection",
        category="Selection",
        description="Toggle visual range selection mode across tree rows",
        action_name="action_visual_range_select",
        bindings=(
            KeyBindingSpec("v", "visual_range_select", "Range Select", show=False),
        ),
        cheat_sheet_section="Selection & Plan Inclusion",
        cheat_sheet_description="Toggle visual range selection (j / k / ↑ / ↓)",
    ),
    CommandSpec(
        id="exclude_selected",
        title="Exclude Selected Files",
        category="Selection",
        description="Exclude selected or focused files from the sorting plan",
        action_name="action_exclude_selected",
        bindings=(KeyBindingSpec("x", "exclude_selected", "Exclude", show=False),),
        cheat_sheet_section="Selection & Plan Inclusion",
        cheat_sheet_description="Exclude selected or focused files",
    ),
    CommandSpec(
        id="include_selected",
        title="Include Selected Files",
        category="Selection",
        description="Include selected or focused files back into the sorting plan",
        action_name="action_include_selected",
        bindings=(KeyBindingSpec("i", "include_selected", "Include", show=False),),
        cheat_sheet_section="Selection & Plan Inclusion",
        cheat_sheet_description="Include selected or focused files",
    ),
    CommandSpec(
        id="reassign_selected",
        title="Reassign to Folder",
        category="Selection",
        description="Reassign selected or focused files to a destination folder",
        action_name="action_reassign_selected",
        bindings=(KeyBindingSpec("r", "reassign_selected", "Reassign", show=False),),
        cheat_sheet_section="Selection & Plan Inclusion",
        cheat_sheet_description="Reassign selected or focused files to a folder",
    ),
    CommandSpec(
        id="invert_selection",
        title="Invert Selection",
        category="Selection",
        description="Invert edit selection across visible plan files",
        action_name="action_invert_selection",
    ),
    # --- Tree ---
    CommandSpec(
        id="collapse_all",
        title="Collapse All",
        category="Tree",
        description="Collapse all destination folders in the plan tree",
        action_name="action_collapse_all",
    ),
    CommandSpec(
        id="expand_all",
        title="Expand All",
        category="Tree",
        description="Expand all destination folders in the plan tree",
        action_name="action_expand_all",
    ),
    # --- Help ---
    CommandSpec(
        id="open_command_palette",
        title="Open Command Palette",
        category="System",
        description="Open command palette overlay",
        action_name="action_open_command_palette",
        bindings=(
            KeyBindingSpec(
                "ctrl+k",
                "open_command_palette",
                "Command Palette",
                show=True,
                priority=True,
                compact_description="Palette",
            ),
        ),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Open command palette overlay",
        show_in_palette=False,
    ),
    CommandSpec(
        id="open_cheat_sheet",
        title="Open Shortcut Cheat Sheet",
        category="Help",
        description="View keyboard shortcuts cheat sheet",
        action_name="action_open_cheat_sheet",
        bindings=(
            KeyBindingSpec(
                "question_mark", "open_cheat_sheet(True)", "Help", show=True
            ),
            KeyBindingSpec("f1", "open_cheat_sheet(False)", "Help (F1)", show=False),
        ),
        shortcut_display="? / F1",
        action_kwargs=(("from_character", False),),
        cheat_sheet_section="Help & System",
        cheat_sheet_description="Open contextual help or shortcut cheat sheet",
    ),
    CommandSpec(
        id="open_troubleshooting_guide",
        title="Open Troubleshooting Guide",
        category="Help",
        description="Open offline searchable troubleshooting guide",
        action_name="action_open_troubleshooting_guide",
    ),
    CommandSpec(
        id="run_diagnostics_doctor",
        title="Run Diagnostics Doctor",
        category="Help",
        description="Open troubleshooting help with live system health checks focused",
        action_name="action_run_diagnostics_doctor",
    ),
    CommandSpec(
        id="export_diagnostics",
        title="Export Diagnostics",
        category="Help",
        description="Export scrubbed diagnostic logs to a secure 0o600 file",
        action_name="action_export_diagnostics",
    ),
    # --- System ---
    CommandSpec(
        id="cancel_active_operation",
        title="Cancel Active Operation",
        category="Workspace",
        description="Stop an active directory scan or file move execution",
        action_name="action_cancel_active_operation",
        bindings=(
            KeyBindingSpec(
                "escape", "cancel_active_operation", "Cancel Operation", show=False
            ),
        ),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Cancel active scan or move operation",
    ),
    CommandSpec(
        id="toggle_daemon",
        title="Toggle Background Daemon",
        category="System",
        description="Toggle background watchdog daemon monitoring pause or resume",
        action_name="action_toggle_daemon",
        bindings=(
            KeyBindingSpec("p", "toggle_daemon(True)", "Toggle Daemon", show=False),
        ),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Toggle background daemon pause / resume",
    ),
    CommandSpec(
        id="open_daemon_manager",
        title="Open Daemon Manager",
        category="System",
        description="Open Daemon Watch Manager to add, start, pause, resume, or stop watched folders",
        action_name="action_open_daemon_manager",
        bindings=(
            KeyBindingSpec(
                "ctrl+t", "open_daemon_manager", "Daemon Manager", show=False
            ),
        ),
        cheat_sheet_section="Application Operations",
        cheat_sheet_description="Open Daemon Watch Manager (add, start, pause, stop watched folders)",
    ),
    CommandSpec(
        id="toggle_character_shortcuts",
        title="Toggle Single-Character Shortcuts",
        category="System",
        description="Enable or disable single-character keyboard shortcuts",
        action_name="action_toggle_character_shortcuts",
        bindings=(
            KeyBindingSpec(
                "ctrl+alt+k",
                "toggle_character_shortcuts",
                "Toggle Shortcuts",
                show=False,
            ),
        ),
        cheat_sheet_section="Help & System",
        cheat_sheet_description="Toggle single-character keyboard shortcuts",
    ),
    CommandSpec(
        id="quit",
        title="Quit Application",
        category="System",
        description="Exit Sortify",
        action_name="action_quit",
        bindings=(KeyBindingSpec("ctrl+q", "quit", "Quit", show=True),),
        cheat_sheet_section="Help & System",
        cheat_sheet_description="Quit application",
    ),
)

_TUI_BINDING_ORDER: tuple[str, ...] = (
    "toggle_selection",
    "exclude_selected",
    "include_selected",
    "reassign_selected",
    "visual_range_select",
    "toggle_select_all",
    "toggle_lock",
    "open_active_rules",
    "rename_node",
    "new_folder",
    "rate_positive",
    "rate_negative",
    "open_settings",
    "switch_profile",
    "open_model_manager",
    "open_command_palette",
    "open_wizard",
    "open_dropzone",
    "open_daemon_manager",
    "toggle_daemon",
    "scan_dir",
    "open_history",
    "open_quarantine_vault",
    "execute_sort",
    "undo_last_sort",
    "open_audit_report",
    "open_extraction_preview",
    "open_selected_file",
    "reveal_selected_file",
    "select_dir",
    "focus_search",
    "sample_corpus",
    "scan_subfolders",
    "open_cheat_sheet",
    "toggle_character_shortcuts",
    "quit",
)

_CHEAT_SHEET_SECTION_ORDER: tuple[str, ...] = (
    "Navigation & Tree Controls",
    "Selection & Plan Inclusion",
    "Application Operations",
    "Help & System",
)

_WIDGET_LEVEL_CHEAT_SHEET_ENTRIES: dict[str, tuple[CheatSheetEntry, ...]] = {
    "Navigation & Tree Controls": (
        CheatSheetEntry(
            "j / k",
            "Move selection down / up (Vim motions)",
            "Navigation & Tree Controls",
        ),
        CheatSheetEntry(
            "h / l",
            "Collapse / expand folder or go to parent/child",
            "Navigation & Tree Controls",
        ),
    ),
    "Selection & Plan Inclusion": (
        CheatSheetEntry(
            "Shift+↑ / ↓",
            "Extend selection across adjacent tree rows",
            "Selection & Plan Inclusion",
        ),
    ),
    "Help & System": (
        CheatSheetEntry(
            "Escape",
            "Close modal dialog",
            "Help & System",
        ),
    ),
}


_COMMANDS_BY_ID: dict[str, CommandSpec] = {spec.id: spec for spec in COMMAND_REGISTRY}

_COMPACT_BINDING_DESCRIPTIONS: dict[tuple[str, str], str] = {
    (binding_spec.key, binding_spec.action): binding_spec.compact_description
    for spec in COMMAND_REGISTRY
    for binding_spec in spec.bindings
    if binding_spec.compact_description
}


def get_compact_binding_description(key: str, action: str, fallback: str) -> str:
    """Return the compact footer label for a ``(key, action)`` pair, falling back to ``fallback``."""
    return _COMPACT_BINDING_DESCRIPTIONS.get((key, action), fallback)


def get_command_by_id(command_id: str) -> CommandSpec | None:
    """Look up a ``CommandSpec`` by its unique identifier."""
    return _COMMANDS_BY_ID.get(command_id)


def build_tui_bindings() -> list[BindingType]:
    """Generate ``AutoSorterTUI.BINDINGS`` from ``COMMAND_REGISTRY``."""
    by_id = {spec.id: spec for spec in COMMAND_REGISTRY}
    bindings: list[BindingType] = []
    seen_ids: set[str] = set()
    for cmd_id in _TUI_BINDING_ORDER:
        spec = by_id.get(cmd_id)
        if spec is None:
            continue
        seen_ids.add(cmd_id)
        for binding_spec in spec.bindings:
            bindings.append(binding_spec.to_binding())
    for spec in COMMAND_REGISTRY:
        if spec.id in seen_ids:
            continue
        for binding_spec in spec.bindings:
            bindings.append(binding_spec.to_binding())
    return bindings


def build_default_palette_catalog() -> list[PaletteCommand]:
    """Return all palette-visible commands from ``COMMAND_REGISTRY`` without filtering."""
    return [
        spec.to_palette_command() for spec in COMMAND_REGISTRY if spec.show_in_palette
    ]


def build_palette_commands(app: Any = None) -> list[PaletteCommand]:
    """Build the command palette catalog, evaluating availability predicates."""
    commands: list[PaletteCommand] = []
    for spec in COMMAND_REGISTRY:
        if not spec.show_in_palette:
            continue
        if spec.is_available is not None and not spec.is_available(app):
            continue
        commands.append(spec.to_palette_command())
    return commands


def extract_modal_cheat_sheet_entries(
    section_title: str,
    bindings: tuple[Any, ...] | list[Any],
) -> list[CheatSheetEntry]:
    """Derive grouped ``CheatSheetEntry`` rows from a Textual modal's ``BINDINGS``."""
    grouped: dict[str, tuple[list[str], str]] = {}
    order: list[str] = []

    for item in bindings:
        if isinstance(item, Binding):
            key = item.key
            action = item.action
            description = item.description
        elif isinstance(item, tuple) and len(item) >= 3:
            key = str(item[0])
            action = str(item[1])
            description = str(item[2])
        else:
            continue

        base = action_base_name(action)
        if base in _MODAL_IGNORED_ACTIONS:
            continue

        formatted_key = format_binding_key(key)
        if not formatted_key:
            continue

        if base not in grouped:
            grouped[base] = ([formatted_key], description)
            order.append(base)
        else:
            keys, existing_desc = grouped[base]
            if formatted_key not in keys:
                keys.append(formatted_key)
            if not existing_desc and description:
                grouped[base] = (keys, description)

    return [
        CheatSheetEntry(
            shortcut=" / ".join(grouped[base][0]),
            description=grouped[base][1],
            section=section_title,
        )
        for base in order
    ]


def _get_registered_modal_sections() -> list[tuple[str, list[CheatSheetEntry]]]:
    """Collect shortcut sections directly from registered modal ``BINDINGS``."""
    from app.ui.modals.command_palette import CommandPaletteModal
    from app.ui.modals.edit import RenameModal
    from app.ui.modals.quarantine import QuarantineVaultModal
    from app.ui.modals.reports import AuditReportModal
    from app.ui.modals.rules import ActiveRuleManagerModal
    from app.ui.modals.session import RollbackConfirmModal

    registered_modals: tuple[tuple[str, type[Any]], ...] = (
        ("Active Rule Manager", ActiveRuleManagerModal),
        ("Audit Report", AuditReportModal),
        ("Command Palette", CommandPaletteModal),
        ("Quarantine Vault", QuarantineVaultModal),
        ("Rename", RenameModal),
        ("Rollback Confirm", RollbackConfirmModal),
    )

    sections: list[tuple[str, list[CheatSheetEntry]]] = []
    for title, modal_cls in registered_modals:
        modal_bindings = getattr(modal_cls, "BINDINGS", ())
        entries = extract_modal_cheat_sheet_entries(title, modal_bindings)
        if entries:
            sections.append((title, entries))
    return sections


def build_cheat_sheet_sections() -> list[tuple[str, list[CheatSheetEntry]]]:
    """Build all categorized sections for ``ShortcutCheatSheetModal``."""
    grouped: dict[str, list[CheatSheetEntry]] = {
        section: [] for section in _CHEAT_SHEET_SECTION_ORDER
    }

    # Prepend widget-level Vim / tree navigation motions
    for section in ("Navigation & Tree Controls",):
        grouped[section].extend(_WIDGET_LEVEL_CHEAT_SHEET_ENTRIES.get(section, ()))

    for spec in COMMAND_REGISTRY:
        if (not spec.bindings and not spec.shortcut_display) or (
            not spec.cheat_sheet_section
        ):
            continue
        section = spec.cheat_sheet_section
        if section not in grouped:
            grouped[section] = []
        grouped[section].append(
            CheatSheetEntry(
                shortcut=spec.shortcut,
                description=spec.cheat_sheet_description or spec.description,
                section=section,
            )
        )

    # Append widget-level entries for Selection & Help sections
    for section in ("Selection & Plan Inclusion", "Help & System"):
        grouped[section].extend(_WIDGET_LEVEL_CHEAT_SHEET_ENTRIES.get(section, ()))

    sections: list[tuple[str, list[CheatSheetEntry]]] = [
        (section, grouped[section])
        for section in _CHEAT_SHEET_SECTION_ORDER
        if grouped.get(section)
    ]
    sections.extend(_get_registered_modal_sections())
    return sections
