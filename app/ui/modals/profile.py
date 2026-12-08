"""Configuration profile switcher modal screen."""

from __future__ import annotations

import contextlib
import os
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

from app.core.rule_scopes import (
    list_profile_names,
    resolve_profile_display_label,
    resolve_profile_settings_path,
)
from app.ui.heading import Heading
from app.ui.layout import ModalBox, ResponsiveModalScreen

_DEFAULT_PROFILE_OPTION_ID = "__default__"


class ProfileSwitcherModal(ResponsiveModalScreen[str | None]):
    """Modal dialog for switching between or creating named configuration profiles."""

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
        max-height: 88%;
    }
    #lbl-active-profile {
        color: $accent;
        text-style: bold;
        margin-bottom: 1;
    }
    #profile-option-list {
        width: 100%;
        height: auto;
        max-height: 10;
        min-height: 3;
        border: solid $primary;
        margin-bottom: 1;
    }
    .create-profile-row {
        width: 100%;
        height: auto;
        margin-bottom: 1;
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
            max-height: 6;
            margin-bottom: 0;
        }
        &.compact .create-profile-row {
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
    ) -> None:
        super().__init__()
        self._current_settings = current_settings
        self._app_dir = app_dir
        self._active_label: str = resolve_profile_display_label(
            current_settings, app_dir=app_dir
        )
        self._profiles: list[str] = list_profile_names(app_dir=app_dir)
        self._option_targets: dict[str, str] = {}
        self._active_option_index: int = 0

    def _resolve_base_app_dir(self) -> Path:
        if self._app_dir is not None:
            return self._app_dir
        from app.config import _resolve_app_dir

        return _resolve_app_dir()

    def _build_profile_options(self) -> list[Option]:
        base_app_dir = self._resolve_base_app_dir()
        default_path = str(base_app_dir / "settings.json")
        self._option_targets = {_DEFAULT_PROFILE_OPTION_ID: default_path}

        is_default_active = self._active_label == "Default"
        default_prompt = "Default (active)" if is_default_active else "Default"
        options: list[Option] = [
            Option(Text(default_prompt), id=_DEFAULT_PROFILE_OPTION_ID)
        ]
        self._active_option_index = 0

        for idx, name in enumerate(self._profiles, start=1):
            opt_id = f"profile:{name}"
            target_path = str(resolve_profile_settings_path(name, app_dir=base_app_dir))
            self._option_targets[opt_id] = target_path
            is_active = name.lower() == self._active_label.lower()
            if is_active:
                self._active_option_index = idx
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
                    f"Active Profile: {self._active_label}",
                    id="lbl-active-profile",
                )
                yield Label("Available Profiles:", id="lbl-profile-list")
                opt_list = OptionList(*options, id="profile-option-list")
                opt_list.tooltip = (
                    "Select Default or a saved configuration profile to activate"
                )
                yield opt_list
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
        """Highlight active profile and emit screen-reader announcement."""
        super().on_mount()
        with contextlib.suppress(NoMatches):
            opt_list = self.query_one("#profile-option-list", OptionList)
            if opt_list.option_count > self._active_option_index:
                opt_list.highlighted = self._active_option_index
            opt_list.focus()
        self.announce(
            f"Opened configuration profile switcher. Active profile: {self._active_label}."
        )

    def _show_error(self, message: str) -> None:
        with contextlib.suppress(NoMatches):
            self.query_one("#lbl-profile-error", Static).update(message)
        self.announce(message, priority="assertive")
        with contextlib.suppress(NoMatches):
            self.query_one("#input-new-profile", Input).focus()

    @on(Input.Changed, "#input-new-profile")
    def on_new_profile_input_changed(self, event: Input.Changed) -> None:
        """Clear validation error banner when the user edits the profile name."""
        _ = event
        with contextlib.suppress(NoMatches):
            self.query_one("#lbl-profile-error", Static).update("")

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
        try:
            opt_list = self.query_one("#profile-option-list", OptionList)
        except NoMatches:
            self.dismiss(None)
            return
        idx = opt_list.highlighted
        if idx is None or idx < 0 or idx >= opt_list.option_count:
            self._show_error(
                "Please select a configuration profile or enter a new name."
            )
            return
        opt = opt_list.get_option_at_index(idx)
        opt_id = str(opt.id or "")
        target_path = self._option_targets.get(opt_id)
        if not target_path:
            self._show_error("Unable to resolve selected configuration profile.")
            return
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
