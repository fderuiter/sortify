"""Configuration profile switcher modal screen."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.widgets import Button, Input, Label, OptionList, Static
from textual.widgets.option_list import Option

from smart_autosorter.core.path_utils import scrub_user_home_paths
from smart_autosorter.core.rule_scopes import (
    list_profile_names,
    resolve_profile_display_label,
    resolve_profile_settings_path,
)
from smart_autosorter.ui.heading import Heading
from smart_autosorter.ui.layout import ModalBox, ResponsiveModalScreen

_DEFAULT_PROFILE_OPTION_ID = "__default__"
_CUSTOM_PROFILE_OPTION_ID = "__custom__"
OPEN_DAEMON_MANAGER_SENTINEL = "__open_daemon_manager__"


def _extract_settings_filepath(settings_or_path: Any) -> str:
    """Extract an expanded absolute filepath from an AppSettings, ScopedSettingsView, or path."""
    if settings_or_path is None:
        return ""
    if isinstance(settings_or_path, (str, os.PathLike)):
        raw = os.fspath(settings_or_path).strip()
    else:
        root = getattr(settings_or_path, "root_settings", settings_or_path)
        fp = getattr(root, "filepath", getattr(root, "_filepath", None))
        raw = os.fspath(fp).strip() if isinstance(fp, (str, os.PathLike)) else ""
    if not raw:
        return ""
    return os.path.abspath(os.path.expanduser(raw))


def _atomic_write_bytes(target_path: Path, payload: bytes) -> None:
    """Write ``payload`` to ``target_path`` atomically via a same-directory temporary file."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(target_path.parent),
            prefix=f".{target_path.stem}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, str(target_path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


class ProfileNamePromptModal(ResponsiveModalScreen[str | None]):
    """Modal prompt for entering a target profile name when cloning or renaming."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .profile-name-prompt-box {
        width: 72%;
        max-width: 64;
        min-width: 34;
        max-height: 75%;
    }
    #input-profile-target-name {
        width: 100%;
        margin-bottom: 1;
    }
    .prompt-error {
        color: $error;
        text-style: bold;
        height: auto;
        margin-bottom: 1;
    }
    .prompt-button-row {
        layout: grid;
        grid-size: 2;
        grid-columns: 1fr 1fr;
        grid-gutter: 0 1;
        min-height: 3;
    }
    .prompt-button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus, Input:focus {
        border: heavy $accent;
        text-style: bold;
    }
    ProfileNamePromptModal {
        &.compact .prompt-button-row Button, &.narrow .prompt-button-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
    }
    """

    def __init__(
        self,
        title: str,
        prompt_label: str,
        confirm_label: str,
        *,
        initial_value: str = "",
        existing_names: list[str] | None = None,
        app_dir: Path | None = None,
    ) -> None:
        super().__init__()
        self._title = title
        self._prompt_label = prompt_label
        self._confirm_label = confirm_label
        self._initial_value = initial_value
        self._existing_names = {name.lower() for name in (existing_names or [])}
        self._app_dir = app_dir

    def compose(self) -> ComposeResult:
        """Compose profile name prompt layout."""
        with ModalBox(classes="profile-name-prompt-box modal-box"):
            yield Heading(
                self._title,
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Vertical(classes="modal-body"):
                yield Label(self._prompt_label, id="lbl-profile-name-prompt")
                inp = Input(
                    value=self._initial_value,
                    placeholder="Enter profile name (e.g. work)...",
                    id="input-profile-target-name",
                )
                inp.tooltip = "Enter a valid profile name without path separators"
                yield inp
                yield Static("", id="lbl-profile-name-error", classes="prompt-error")
            with Horizontal(classes="prompt-button-row"):
                btn_cancel = Button(
                    "Cancel", id="btn-cancel-profile-name", variant="default"
                )
                btn_cancel.tooltip = "Cancel and return to profile switcher"
                yield btn_cancel
                btn_confirm = Button(
                    self._confirm_label,
                    id="btn-confirm-profile-name",
                    variant="primary",
                )
                btn_confirm.tooltip = f"{self._confirm_label} using the entered name"
                yield btn_confirm

    def on_mount(self) -> None:
        """Focus name input and announce prompt."""
        super().on_mount()
        with contextlib.suppress(NoMatches):
            self.query_one("#input-profile-target-name", Input).focus()
        self.announce(f"{self._title}. {self._prompt_label}")

    def _show_error(self, message: str) -> None:
        with contextlib.suppress(NoMatches):
            self.query_one("#lbl-profile-name-error", Static).update(message)
        self.announce(message, priority="assertive")
        with contextlib.suppress(NoMatches):
            self.query_one("#input-profile-target-name", Input).focus()

    def _submit(self, raw_value: str) -> None:
        try:
            target = resolve_profile_settings_path(raw_value, app_dir=self._app_dir)
        except ValueError as exc:
            self._show_error(str(exc))
            return
        stem = target.stem
        if stem.lower() in self._existing_names or target.exists():
            self._show_error(
                f"A profile named '{stem}' already exists. Choose a different name."
            )
            return
        self.dismiss(stem)

    @on(Input.Changed, "#input-profile-target-name")
    def on_input_changed(self, event: Input.Changed) -> None:
        """Clear error banner on edit."""
        _ = event
        with contextlib.suppress(NoMatches):
            self.query_one("#lbl-profile-name-error", Static).update("")

    @on(Input.Submitted, "#input-profile-target-name")
    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Submit profile name on Enter."""
        event.stop()
        self._submit(event.value)

    @on(Button.Pressed, "#btn-confirm-profile-name")
    def action_confirm(self) -> None:
        """Validate and submit entered profile name."""
        raw = ""
        with contextlib.suppress(NoMatches):
            raw = self.query_one("#input-profile-target-name", Input).value
        self._submit(raw)

    @on(Button.Pressed, "#btn-cancel-profile-name")
    def action_cancel(self) -> None:
        """Cancel and close prompt."""
        self.dismiss(None)


class ProfileDeleteConfirmModal(ResponsiveModalScreen[bool]):
    """Confirmation dialog for deleting a saved configuration profile."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .profile-delete-confirm-box {
        width: 72%;
        max-width: 64;
        min-width: 34;
        max-height: 75%;
    }
    .delete-confirm-message {
        height: auto;
        margin-bottom: 1;
    }
    .delete-button-row {
        layout: grid;
        grid-size: 2;
        grid-columns: 1fr 1fr;
        grid-gutter: 0 1;
        min-height: 3;
    }
    .delete-button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus {
        border: heavy $accent;
        text-style: bold;
    }
    ProfileDeleteConfirmModal {
        &.compact .delete-button-row Button, &.narrow .delete-button-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
    }
    """

    def __init__(self, profile_name: str, profile_path: str) -> None:
        super().__init__()
        self._profile_name = profile_name
        self._profile_path = profile_path

    def compose(self) -> ComposeResult:
        """Compose delete confirmation layout."""
        display_path = scrub_user_home_paths(self._profile_path)
        with ModalBox(classes="profile-delete-confirm-box modal-box"):
            yield Heading(
                "Delete Configuration Profile",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Vertical(classes="modal-body"):
                yield Static(
                    f"Delete saved profile '{self._profile_name}' ({display_path})? This cannot be undone.",
                    id="lbl-delete-profile-message",
                    classes="delete-confirm-message",
                )
            with Horizontal(classes="delete-button-row"):
                btn_cancel = Button(
                    "Cancel", id="btn-cancel-delete-profile", variant="default"
                )
                btn_cancel.tooltip = "Keep this profile and return to profile switcher"
                yield btn_cancel
                btn_confirm = Button(
                    "Delete Profile", id="btn-confirm-delete-profile", variant="error"
                )
                btn_confirm.tooltip = (
                    f"Permanently delete profile '{self._profile_name}'"
                )
                yield btn_confirm

    def on_mount(self) -> None:
        """Focus cancel button by default for destructive confirmation safety."""
        super().on_mount()
        with contextlib.suppress(NoMatches):
            self.query_one("#btn-cancel-delete-profile", Button).focus()
        self.announce(
            f"Confirm deletion of configuration profile '{self._profile_name}'.",
            priority="assertive",
        )

    @on(Button.Pressed, "#btn-confirm-delete-profile")
    def action_confirm(self) -> None:
        """Confirm profile deletion."""
        self.dismiss(True)

    @on(Button.Pressed, "#btn-cancel-delete-profile")
    def action_cancel(self) -> None:
        """Cancel profile deletion."""
        self.dismiss(False)


class ProfileSwitcherModal(ResponsiveModalScreen[str | None]):
    """Modal dialog for switching between, creating, cloning, renaming, or deleting configuration profiles."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .profile-switcher-box {
        width: 82%;
        max-width: 78;
        min-width: 38;
        max-height: 94%;
    }
    #lbl-active-profile {
        color: $accent;
        text-style: bold;
        margin-bottom: 0;
    }
    #profile-option-list {
        width: 100%;
        height: auto;
        max-height: 6;
        min-height: 3;
        border: solid $primary;
        margin-bottom: 0;
    }
    .profile-actions-row {
        layout: grid;
        grid-size: 3;
        grid-columns: 1fr 1fr 1fr;
        grid-gutter: 0 1;
        height: auto;
        min-height: 3;
        margin-bottom: 0;
    }
    .profile-actions-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    .create-profile-row {
        width: 100%;
        height: auto;
        margin-bottom: 0;
        align-vertical: middle;
    }
    #input-new-profile {
        width: 1fr;
        margin-right: 1;
    }
    #btn-create-profile {
        width: auto;
        min-width: 16;
    }
    .daemon-warning-banner {
        width: 100%;
        height: auto;
        border: solid $warning;
        border-left: heavy $warning;
        padding: 0 1;
        margin-bottom: 0;
        align-vertical: middle;
    }
    .daemon-warning-text {
        width: 1fr;
        height: auto;
        color: $warning;
        margin-right: 1;
    }
    #btn-open-daemon-manager {
        width: auto;
        min-width: 18;
    }
    .error-banner {
        color: $error;
        text-style: bold;
        height: auto;
    }
    .button-row {
        layout: grid;
        grid-size: 2;
        grid-columns: 1fr 1fr;
        grid-gutter: 0 1;
        min-height: 3;
    }
    .button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus, Input:focus, OptionList:focus {
        border: heavy $accent;
        text-style: bold;
    }
    ProfileSwitcherModal {
        &.compact #lbl-active-profile {
            margin-bottom: 0;
        }
        &.compact #profile-option-list {
            max-height: 5;
            margin-bottom: 0;
        }
        &.compact .profile-actions-row {
            margin-bottom: 0;
            min-height: 1;
        }
        &.compact .profile-actions-row Button, &.narrow .profile-actions-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
        &.compact .create-profile-row {
            margin-bottom: 0;
        }
        &.compact .daemon-warning-banner {
            margin-bottom: 0;
        }
        &.compact .button-row Button, &.narrow .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
        &.narrow .create-profile-row {
            layout: vertical;
        }
        &.narrow #input-new-profile {
            width: 100%;
            margin-right: 0;
            margin-bottom: 0;
        }
        &.narrow #btn-create-profile {
            width: 100%;
            height: 1;
            min-height: 1;
            border: none;
        }
        &.narrow .daemon-warning-banner {
            layout: vertical;
        }
        &.narrow .daemon-warning-text {
            width: 100%;
            margin-right: 0;
        }
        &.narrow #btn-open-daemon-manager {
            width: 100%;
            height: 1;
            min-height: 1;
            border: none;
        }
        &.narrow .button-row {
            grid-size: 2;
            grid-columns: 1fr 1fr;
        }
    }
    """

    def __init__(
        self,
        current_settings: Any = None,
        app_dir: Path | None = None,
        active_daemons: list[str] | None = None,
    ) -> None:
        super().__init__()
        self._current_settings = current_settings
        self._app_dir = app_dir
        self._active_filepath: str = _extract_settings_filepath(current_settings)
        self._active_label: str = resolve_profile_display_label(
            current_settings, app_dir=app_dir
        )
        self._is_custom_settings_file: bool = self._detect_custom_settings_file()
        self._profiles: list[str] = list_profile_names(app_dir=app_dir)
        self._option_targets: dict[str, str] = {}
        self._active_option_index: int = 0
        self._active_daemons: list[str] = [
            d.strip()
            for d in (active_daemons or [])
            if isinstance(d, str) and d.strip()
        ]

    def _resolve_base_app_dir(self) -> Path:
        if self._app_dir is not None:
            return self._app_dir
        from smart_autosorter.config import _resolve_app_dir

        return _resolve_app_dir()

    def _detect_custom_settings_file(self) -> bool:
        if not self._active_filepath:
            return False
        base_app_dir = self._resolve_base_app_dir()
        candidate = os.path.normcase(os.path.realpath(self._active_filepath))
        default_path = os.path.normcase(
            os.path.realpath(os.path.abspath(str(base_app_dir / "settings.json")))
        )
        if candidate == default_path:
            return False
        profiles_dir = os.path.normcase(
            os.path.realpath(os.path.abspath(str(base_app_dir / "profiles")))
        )
        basename = os.path.basename(self._active_filepath)
        if os.path.dirname(candidate) == profiles_dir and basename.lower().endswith(
            ".json"
        ):
            return False
        return True

    def _format_active_header(self) -> str:
        if self._is_custom_settings_file:
            return f"Active Profile: {self._active_label} (Custom)"
        return f"Active Profile: {self._active_label}"

    def _format_daemon_warning(self) -> str:
        if not self._active_daemons:
            return ""
        scrubbed = [scrub_user_home_paths(d) for d in self._active_daemons]
        if len(scrubbed) == 1:
            return (
                f"Active daemon on {scrubbed[0]} still uses "
                f"{self._active_label} after switching."
            )
        preview = ", ".join(scrubbed[:2])
        suffix = f" (+{len(scrubbed) - 2} more)" if len(scrubbed) > 2 else ""
        return (
            f"{len(scrubbed)} active daemons ({preview}{suffix}) still use "
            f"{self._active_label} after switching."
        )

    def _build_profile_options(self) -> list[Option]:
        base_app_dir = self._resolve_base_app_dir()
        default_path = str(base_app_dir / "settings.json")
        self._option_targets = {}
        options: list[Option] = []
        self._active_option_index = 0

        if self._is_custom_settings_file and self._active_filepath:
            self._option_targets[_CUSTOM_PROFILE_OPTION_ID] = self._active_filepath
            custom_prompt = f"{self._active_label} (Custom · active)"
            options.append(Option(Text(custom_prompt), id=_CUSTOM_PROFILE_OPTION_ID))
            self._active_option_index = 0

        self._option_targets[_DEFAULT_PROFILE_OPTION_ID] = default_path
        is_default_active = (
            not self._is_custom_settings_file and self._active_label == "Default"
        )
        default_prompt = "Default (active)" if is_default_active else "Default"
        if is_default_active:
            self._active_option_index = len(options)
        options.append(Option(Text(default_prompt), id=_DEFAULT_PROFILE_OPTION_ID))

        for name in self._profiles:
            opt_id = f"profile:{name}"
            target_path = str(resolve_profile_settings_path(name, app_dir=base_app_dir))
            self._option_targets[opt_id] = target_path
            is_active = (
                not self._is_custom_settings_file
                and name.lower() == self._active_label.lower()
            )
            if is_active:
                self._active_option_index = len(options)
            prompt = f"{name} (active)" if is_active else name
            options.append(Option(Text(prompt), id=opt_id))

        return options

    def compose(self) -> ComposeResult:
        """Compose profile switcher modal layout."""
        options = self._build_profile_options()
        with ModalBox(classes="profile-switcher-box modal-box"):
            yield Heading(
                "Switch Configuration Profile",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Vertical(classes="modal-body"):
                yield Label(
                    self._format_active_header(),
                    id="lbl-active-profile",
                )
                yield Label("Available Profiles:", id="lbl-profile-list")
                opt_list = OptionList(*options, id="profile-option-list")
                opt_list.tooltip = "Select Default, active custom file, or a saved configuration profile"
                yield opt_list
                with Horizontal(classes="profile-actions-row"):
                    btn_clone = Button(
                        "Clone", id="btn-clone-profile", variant="default"
                    )
                    btn_clone.tooltip = "Clone the highlighted configuration profile to a new saved profile"
                    yield btn_clone
                    btn_rename = Button(
                        "Rename", id="btn-rename-profile", variant="default"
                    )
                    btn_rename.tooltip = "Rename the highlighted saved profile"
                    yield btn_rename
                    btn_delete = Button(
                        "Delete", id="btn-delete-profile", variant="error"
                    )
                    btn_delete.tooltip = "Delete the highlighted saved profile"
                    yield btn_delete
                yield Label("Create & Activate New Profile:", id="lbl-new-profile")
                with Horizontal(classes="create-profile-row"):
                    inp = Input(
                        placeholder="Enter new profile name (e.g. work)...",
                        id="input-new-profile",
                    )
                    inp.tooltip = "Enter a new named profile to create under ~/.autosorter/profiles/"
                    yield inp
                    btn_create = Button(
                        "Create & Switch",
                        id="btn-create-profile",
                        variant="success",
                    )
                    btn_create.tooltip = (
                        "Create and immediately switch to the entered profile name"
                    )
                    yield btn_create
                if self._active_daemons:
                    with Horizontal(
                        id="daemon-warning-banner", classes="daemon-warning-banner"
                    ):
                        yield Static(
                            self._format_daemon_warning(),
                            id="lbl-daemon-warning",
                            classes="daemon-warning-text",
                        )
                        btn_daemon = Button(
                            "Open Daemon Manager",
                            id="btn-open-daemon-manager",
                            variant="default",
                        )
                        btn_daemon.tooltip = (
                            "Open Daemon Manager to inspect or restart active daemons"
                        )
                        yield btn_daemon
                yield Static("", id="lbl-profile-error", classes="error-banner")
            with Horizontal(classes="button-row"):
                btn_cancel = Button(
                    "Cancel", id="btn-cancel-profile", variant="default"
                )
                btn_cancel.tooltip = "Cancel profile switch and close dialog"
                yield btn_cancel
                btn_switch = Button(
                    "Switch Profile", id="btn-switch-profile", variant="primary"
                )
                btn_switch.tooltip = "Activate the highlighted or entered profile"
                yield btn_switch

    def on_mount(self) -> None:
        """Highlight active profile, sync action buttons, and emit screen-reader announcement."""
        super().on_mount()
        with contextlib.suppress(NoMatches):
            opt_list = self.query_one("#profile-option-list", OptionList)
            if opt_list.option_count > self._active_option_index:
                opt_list.highlighted = self._active_option_index
            opt_list.focus()
        self._update_lifecycle_buttons()
        announcement = f"Opened configuration profile switcher. Active profile: {self._active_label}."
        if self._active_daemons:
            announcement = f"{announcement} {self._format_daemon_warning()}"
        self.announce(announcement)

    def _get_highlighted_option_info(self) -> tuple[str, str] | None:
        """Return ``(option_id, target_path)`` for the currently highlighted option."""
        try:
            opt_list = self.query_one("#profile-option-list", OptionList)
        except NoMatches:
            return None
        idx = opt_list.highlighted
        if idx is None or idx < 0 or idx >= opt_list.option_count:
            return None
        opt = opt_list.get_option_at_index(idx)
        opt_id = str(opt.id or "")
        target_path = self._option_targets.get(opt_id)
        if not target_path:
            return None
        return opt_id, target_path

    def _is_protected_option(self, opt_id: str) -> bool:
        return opt_id in (_DEFAULT_PROFILE_OPTION_ID, _CUSTOM_PROFILE_OPTION_ID)

    def _update_lifecycle_buttons(self) -> None:
        info = self._get_highlighted_option_info()
        has_selection = info is not None
        is_protected = True if info is None else self._is_protected_option(info[0])
        with contextlib.suppress(NoMatches):
            self.query_one("#btn-clone-profile", Button).disabled = not has_selection
        with contextlib.suppress(NoMatches):
            self.query_one("#btn-rename-profile", Button).disabled = is_protected
        with contextlib.suppress(NoMatches):
            self.query_one("#btn-delete-profile", Button).disabled = is_protected

    def _refresh_profile_list(self, highlight_option_id: str | None = None) -> None:
        """Reload profiles from disk and refresh the OptionList without closing the modal."""
        self._profiles = list_profile_names(app_dir=self._app_dir)
        options = self._build_profile_options()
        with contextlib.suppress(NoMatches):
            self.query_one("#lbl-active-profile", Label).update(
                self._format_active_header()
            )
        with contextlib.suppress(NoMatches):
            opt_list = self.query_one("#profile-option-list", OptionList)
            opt_list.clear_options()
            opt_list.add_options(options)
            target_idx = self._active_option_index
            if highlight_option_id:
                for idx, opt in enumerate(options):
                    if str(opt.id or "") == highlight_option_id:
                        target_idx = idx
                        break
            if opt_list.option_count > 0:
                opt_list.highlighted = min(
                    max(target_idx, 0), opt_list.option_count - 1
                )
            opt_list.focus()
        self._update_lifecycle_buttons()

    @on(OptionList.OptionHighlighted, "#profile-option-list")
    def on_profile_option_highlighted(
        self, event: OptionList.OptionHighlighted
    ) -> None:
        """Enable or disable Rename/Delete based on whether the highlighted entry is protected."""
        _ = event
        self._update_lifecycle_buttons()

    def _show_error(self, message: str, *, focus_input: bool = True) -> None:
        with contextlib.suppress(NoMatches):
            self.query_one("#lbl-profile-error", Static).update(message)
        self.announce(message, priority="assertive")
        if focus_input:
            with contextlib.suppress(NoMatches):
                self.query_one("#input-new-profile", Input).focus()

    def _clear_error(self) -> None:
        with contextlib.suppress(NoMatches):
            self.query_one("#lbl-profile-error", Static).update("")

    @on(Input.Changed, "#input-new-profile")
    def on_new_profile_input_changed(self, event: Input.Changed) -> None:
        """Clear validation error banner when the user edits the profile name."""
        _ = event
        self._clear_error()

    def _read_profile_bytes_for_clone(self, source_path: str) -> bytes:
        src = Path(source_path)
        if src.is_file():
            return src.read_bytes()
        if self._current_settings is not None:
            root = getattr(
                self._current_settings, "root_settings", self._current_settings
            )
            model = getattr(root, "_settings_model", None)
            if model is not None and hasattr(model, "model_dump"):
                return (
                    json.dumps(model.model_dump(mode="json"), indent=2) + "\n"
                ).encode("utf-8")
        return b"{}\n"

    @on(Button.Pressed, "#btn-clone-profile")
    def action_clone_profile(self) -> None:
        """Clone the highlighted configuration profile into a new saved profile."""
        info = self._get_highlighted_option_info()
        if info is None:
            self._show_error("Select a profile to clone.", focus_input=False)
            return
        opt_id, source_path = info
        base_app_dir = self._resolve_base_app_dir()
        if opt_id.startswith("profile:"):
            source_stem = opt_id.split(":", 1)[1]
        elif opt_id == _CUSTOM_PROFILE_OPTION_ID:
            source_stem = Path(source_path).stem or "custom"
        else:
            source_stem = "default"

        def _on_clone_name(new_name: str | None) -> None:
            if not new_name:
                return
            try:
                target_path = resolve_profile_settings_path(
                    new_name, app_dir=base_app_dir
                )
                payload = self._read_profile_bytes_for_clone(source_path)
                _atomic_write_bytes(target_path, payload)
            except (ValueError, OSError) as exc:
                self._show_error(f"Failed to clone profile: {exc}", focus_input=False)
                return
            self._clear_error()
            self._refresh_profile_list(
                highlight_option_id=f"profile:{target_path.stem}"
            )
            self.announce(f"Cloned profile to '{target_path.stem}'.")

        self.app.push_screen(
            ProfileNamePromptModal(
                title="Clone Profile",
                prompt_label=f"Enter name for copy of '{source_stem}':",
                confirm_label="Clone Profile",
                initial_value=f"{source_stem}-copy",
                existing_names=self._profiles,
                app_dir=base_app_dir,
            ),
            _on_clone_name,
        )

    @on(Button.Pressed, "#btn-rename-profile")
    def action_rename_profile(self) -> None:
        """Rename the highlighted saved configuration profile atomically."""
        info = self._get_highlighted_option_info()
        if info is None:
            self._show_error("Select a saved profile to rename.", focus_input=False)
            return
        opt_id, source_path = info
        if self._is_protected_option(opt_id) or not opt_id.startswith("profile:"):
            self._show_error(
                "Default and custom settings files cannot be renamed.",
                focus_input=False,
            )
            return

        source_name = opt_id.split(":", 1)[1]
        base_app_dir = self._resolve_base_app_dir()

        def _on_rename_name(new_name: str | None) -> None:
            if not new_name:
                return
            try:
                target_path = resolve_profile_settings_path(
                    new_name, app_dir=base_app_dir
                )
                src = Path(source_path)
                if not src.is_file():
                    self._show_error(
                        f"Profile file for '{source_name}' was not found on disk.",
                        focus_input=False,
                    )
                    return
                os.replace(str(src), str(target_path))
            except (ValueError, OSError) as exc:
                self._show_error(f"Failed to rename profile: {exc}", focus_input=False)
                return

            if self._active_filepath and os.path.normcase(
                os.path.abspath(source_path)
            ) == os.path.normcase(os.path.abspath(self._active_filepath)):
                new_abs = os.path.abspath(str(target_path))
                self._active_filepath = new_abs
                self._active_label = target_path.stem
                if self._current_settings is not None:
                    root = getattr(
                        self._current_settings, "root_settings", self._current_settings
                    )
                    if hasattr(root, "_filepath"):
                        root._filepath = new_abs
                update_status = getattr(self.app, "update_status", None)
                if callable(update_status):
                    with contextlib.suppress(Exception):
                        update_status()

            self._clear_error()
            self._refresh_profile_list(
                highlight_option_id=f"profile:{target_path.stem}"
            )
            self.announce(f"Renamed profile '{source_name}' to '{target_path.stem}'.")

        self.app.push_screen(
            ProfileNamePromptModal(
                title="Rename Profile",
                prompt_label=f"Enter new name for profile '{source_name}':",
                confirm_label="Rename Profile",
                initial_value=source_name,
                existing_names=self._profiles,
                app_dir=base_app_dir,
            ),
            _on_rename_name,
        )

    @on(Button.Pressed, "#btn-delete-profile")
    def action_delete_profile(self) -> None:
        """Delete the highlighted saved configuration profile after confirmation."""
        info = self._get_highlighted_option_info()
        if info is None:
            self._show_error("Select a saved profile to delete.", focus_input=False)
            return
        opt_id, source_path = info
        if self._is_protected_option(opt_id) or not opt_id.startswith("profile:"):
            self._show_error(
                "Default and custom settings files cannot be deleted.",
                focus_input=False,
            )
            return

        source_name = opt_id.split(":", 1)[1]
        if self._active_filepath and os.path.normcase(
            os.path.abspath(source_path)
        ) == os.path.normcase(os.path.abspath(self._active_filepath)):
            self._show_error(
                "Cannot delete the currently active profile. Switch to another profile first.",
                focus_input=False,
            )
            return

        def _on_delete_confirmed(confirmed: bool | None) -> None:
            if not confirmed:
                return
            try:
                if os.path.exists(source_path):
                    os.unlink(source_path)
            except OSError as exc:
                self._show_error(f"Failed to delete profile: {exc}", focus_input=False)
                return
            self._clear_error()
            self._refresh_profile_list()
            self.announce(f"Deleted profile '{source_name}'.")

        self.app.push_screen(
            ProfileDeleteConfirmModal(
                profile_name=source_name,
                profile_path=source_path,
            ),
            _on_delete_confirmed,
        )

    @on(Button.Pressed, "#btn-open-daemon-manager")
    def action_open_daemon_manager(self) -> None:
        """Close profile switcher and request opening Daemon Manager."""
        self.announce("Opening Daemon Manager.")
        self.dismiss(OPEN_DAEMON_MANAGER_SENTINEL)

    def _activate_new_profile_name(self, raw_name: str) -> None:
        try:
            target = resolve_profile_settings_path(
                raw_name, app_dir=self._resolve_base_app_dir()
            )
        except ValueError as exc:
            self._show_error(str(exc))
            return
        stem = target.stem
        self.announce(f"Selected configuration profile '{stem}'.")
        self.dismiss(os.path.abspath(str(target)))

    def _activate_highlighted_option(self) -> None:
        info = self._get_highlighted_option_info()
        if info is None:
            self._show_error(
                "Please select a configuration profile or enter a new name."
            )
            return
        _, target_path = info
        label = resolve_profile_display_label(
            target_path, app_dir=self._resolve_base_app_dir()
        )
        self.announce(f"Selected configuration profile '{label}'.")
        self.dismiss(os.path.abspath(target_path))

    @on(OptionList.OptionSelected, "#profile-option-list")
    def on_profile_option_selected(self, event: OptionList.OptionSelected) -> None:
        """Activate profile immediately when selected from the option list."""
        event.stop()
        opt_id = str(event.option.id or "")
        target_path = self._option_targets.get(opt_id)
        if not target_path:
            self._show_error("Unable to resolve selected configuration profile.")
            return
        label = resolve_profile_display_label(
            target_path, app_dir=self._resolve_base_app_dir()
        )
        self.announce(f"Selected configuration profile '{label}'.")
        self.dismiss(os.path.abspath(target_path))

    @on(Input.Submitted, "#input-new-profile")
    def on_new_profile_submitted(self, event: Input.Submitted) -> None:
        """Create and switch to the entered profile name when Enter is pressed."""
        event.stop()
        self._activate_new_profile_name(event.value)

    @on(Button.Pressed, "#btn-create-profile")
    def action_create_profile(self) -> None:
        """Validate and activate the new profile name from the input field."""
        try:
            raw_name = self.query_one("#input-new-profile", Input).value
        except NoMatches:
            raw_name = ""
        self._activate_new_profile_name(raw_name)

    @on(Button.Pressed, "#btn-switch-profile")
    def action_switch_profile(self) -> None:
        """Activate new profile name if entered, otherwise the highlighted list option."""
        raw_name = ""
        with contextlib.suppress(NoMatches):
            raw_name = self.query_one("#input-new-profile", Input).value.strip()
        if raw_name:
            self._activate_new_profile_name(raw_name)
            return
        self._activate_highlighted_option()

    @on(Button.Pressed, "#btn-cancel-profile")
    def action_cancel(self) -> None:
        """Cancel profile switching and close the modal."""
        self.announce("Cancelled profile switch.")
        self.dismiss(None)
