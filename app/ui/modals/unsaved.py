"""Shared unsaved-changes confirmation modal and dirty-state guard mixin."""

import contextlib
from collections.abc import Callable
from typing import Any

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from app.ui.heading import Heading
from app.ui.layout import ModalBox, ResponsiveModalScreen


class UnsavedChangesModal(ResponsiveModalScreen[str]):
    """Reusable confirmation dialog shown when dismissing an editor with unsaved edits."""

    DEFAULT_CLASSES = "unsaved-changes-modal"

    TITLE_TEXT: str = "Unsaved Changes"
    INFO_MESSAGE: str = "You have unsaved changes."
    WARNING_MESSAGE: str = (
        "Choose Save & Close to apply them, Discard Changes to close without saving, "
        "or Keep Editing to continue editing."
    )
    INFO_WIDGET_ID: str = "lbl-unsaved-info"
    WARNING_WIDGET_ID: str = "lbl-unsaved-warning"
    ANNOUNCEMENT_TEXT: str = (
        "Unsaved changes. Choose Save & Close, Discard Changes, or Keep Editing."
    )

    BINDINGS = [
        Binding("escape", "cancel", "Keep editing", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .unsaved-changes-modal .modal-box {
        border: thick $warning;
        max-width: 74;
        height: auto;
    }
    .unsaved-changes-modal .modal-body {
        height: auto;
    }
    .unsaved-changes-modal .modal-title {
        color: $warning;
    }
    .unsaved-info-label {
        width: 100%;
        height: auto;
        margin-top: 1;
        color: $text;
    }
    .unsaved-warning-label {
        width: 100%;
        height: auto;
        margin-top: 1;
        margin-bottom: 1;
        color: $warning;
        text-style: bold;
    }
    .unsaved-changes-modal .button-row {
        dock: none;
        layout: grid;
        grid-size: 3;
        grid-columns: 1fr 1fr 1fr;
        grid-gutter: 0 1;
        min-height: 3;
    }
    .unsaved-changes-modal .button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus {
        border: heavy $accent;
        text-style: bold;
    }
    .unsaved-changes-modal {
        &.compact .unsaved-info-label {
            margin-top: 0;
        }
        &.compact .unsaved-warning-label {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
            padding: 0;
        }
        &.narrow .button-row {
            layout: grid;
            grid-size: 1;
            grid-columns: 1fr;
        }
        &.narrow .button-row Button {
            width: 100%;
            min-width: 0;
            margin: 0;
        }
    }
    """

    _BUTTON_DECISIONS: dict[str, str] = {
        "btn-keep-editing": "keep",
        "btn-discard-changes": "discard",
        "btn-save-and-close": "save",
    }

    def __init__(
        self,
        *,
        title: str | None = None,
        info_message: str | None = None,
        warning_message: str | None = None,
        info_widget_id: str | None = None,
        warning_widget_id: str | None = None,
        announcement_text: str | None = None,
    ) -> None:
        super().__init__()
        self._title_text = self.TITLE_TEXT if title is None else title
        self._info_message = self.INFO_MESSAGE if info_message is None else info_message
        self._warning_message = (
            self.WARNING_MESSAGE if warning_message is None else warning_message
        )
        self._info_widget_id = (
            self.INFO_WIDGET_ID if info_widget_id is None else info_widget_id
        )
        self._warning_widget_id = (
            self.WARNING_WIDGET_ID if warning_widget_id is None else warning_widget_id
        )
        self._announcement_text = (
            self.ANNOUNCEMENT_TEXT if announcement_text is None else announcement_text
        )

    def compose(self) -> ComposeResult:
        """Compose unsaved-changes confirmation modal."""
        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield Heading(self._title_text, level=1, classes="modal-title")
                yield Static(
                    self._info_message,
                    classes="unsaved-info-label",
                    id=self._info_widget_id,
                    markup=False,
                )
                yield Static(
                    self._warning_message,
                    classes="unsaved-warning-label",
                    id=self._warning_widget_id,
                    markup=False,
                )
            with Horizontal(classes="button-row"):
                yield Button(
                    "Keep Editing",
                    id="btn-keep-editing",
                    variant="default",
                )
                yield Button(
                    "Discard Changes",
                    id="btn-discard-changes",
                    variant="error",
                )
                yield Button(
                    "Save & Close",
                    id="btn-save-and-close",
                    variant="primary",
                )

    def on_mount(self) -> None:
        """Focus Keep Editing and announce unsaved changes."""
        super().on_mount()
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            self.query_one("#btn-keep-editing", Button).focus()
        self.announce(self._announcement_text, priority="assertive")

    @on(Button.Pressed)
    def _on_button_pressed(self, event: Button.Pressed) -> None:
        """Dismiss with the decision matching the pressed button."""
        decision = self._BUTTON_DECISIONS.get(event.button.id or "")
        if decision is not None:
            self.dismiss(decision)

    def action_save_and_close(self) -> None:
        """Confirm saving pending changes and closing the parent modal."""
        self.dismiss(self._BUTTON_DECISIONS["btn-save-and-close"])

    def action_discard_changes(self) -> None:
        """Confirm discarding pending changes and closing the parent modal."""
        self.dismiss(self._BUTTON_DECISIONS["btn-discard-changes"])

    def action_cancel(self) -> None:
        """Return to the parent modal with edits intact."""
        self.dismiss(self._BUTTON_DECISIONS["btn-keep-editing"])


class _UnsavedChangesGuardMixin:
    """Shared dirty-state dismissal guard for editing modal screens."""

    def _confirm_or_dismiss_unsaved(
        self,
        *,
        has_unsaved: Callable[[], bool],
        modal_factory: Callable[[], ModalScreen[str]],
        on_save: Callable[[], Any],
        on_dismiss: Callable[[], None],
        keep_editing_announcement: str = "",
        dismiss_after_save: bool = False,
    ) -> None:
        """Dismiss immediately when clean, or prompt via an unsaved-changes confirmation modal."""
        try:
            active_app: Any = getattr(self, "app", None)
        except (RuntimeError, AttributeError, LookupError):
            active_app = None

        if not has_unsaved() or active_app is None:
            on_dismiss()
            return

        def _on_unsaved_decision(decision: str | None) -> None:
            if decision == "discard":
                on_dismiss()
                return
            if decision == "save":
                saved = on_save()
                if dismiss_after_save and saved:
                    on_dismiss()
                return
            if keep_editing_announcement:
                announce_fn = getattr(self, "announce", None)
                if callable(announce_fn):
                    announce_fn(keep_editing_announcement, priority="polite")

        active_app.push_screen(modal_factory(), _on_unsaved_decision)
