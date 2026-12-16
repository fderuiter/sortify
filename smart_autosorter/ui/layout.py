"""Responsive layout behaviour and shared modal base screen for TUI dialogs."""

import contextlib
import threading
from collections import deque
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any, ClassVar

from textual import events
from textual.app import AppError, ComposeResult, ScreenError
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches, QueryError
from textual.screen import ModalScreen, ScreenResultType
from textual.widget import Widget
from textual.widgets import DataTable, Static

from smart_autosorter.ui.a11y import A11yMixin

BASE_MODAL_CSS = """
ResponsiveModalScreen {
    align: center middle;
    background: rgba(0, 0, 0, 0.6);
    &.compact .modal-box {
        padding: 0 1;
        width: 96%;
        max-height: 96%;
    }
    &.narrow .modal-box {
        padding: 0 1;
        width: 96%;
    }
    &.compact .modal-title {
        margin-bottom: 0;
    }
    &.compact .button-row {
        margin-top: 0;
        min-height: 1;
    }
    &.compact .button-row Button {
        height: 1;
        min-height: 1;
        border: none;
    }
    &.compact .modal-action-bar {
        margin-top: 0;
        min-height: 1;
    }
    &.compact .modal-action-bar Button {
        height: 1;
        min-height: 1;
        border: none;
        padding: 0 1;
    }
    &.compact .modal-busy-banner {
        border: none;
        padding: 0;
        margin-top: 0;
        margin-bottom: 0;
    }
    &.narrow .modal-action-bar.modal-action-flex {
        layout: vertical;
        height: auto;
        min-height: 0;
        align: left top;
    }
    &.narrow .modal-action-bar.modal-action-flex .modal-action-spacer {
        display: none;
    }
    &.narrow .modal-action-bar.modal-action-flex .modal-action-slot {
        width: 100%;
        height: auto;
        align: left middle;
    }
    &.narrow .modal-action-bar.modal-action-flex .modal-action-right {
        align: right middle;
    }
    &.narrow .modal-action-bar.modal-action-flex Button {
        min-width: 0;
        padding: 0 1;
    }
}
.modal-box {
    padding: 1 2;
    background: $panel;
    border: thick $primary;
    width: 90%;
    max-width: 80;
    min-width: 30;
    height: auto;
    max-height: 90%;
    overflow-y: hidden;
}
.modal-body {
    width: 100%;
    height: 1fr;
    min-height: 0;
    overflow-y: auto;
}
.modal-footer {
    dock: bottom;
    width: 100%;
    height: auto;
}
.modal-title {
    text-style: bold;
    color: $accent;
    margin-bottom: 1;
}
.button-row {
    dock: bottom;
    width: 100%;
    margin-top: 1;
    height: auto;
    align: right middle;
}
.modal-footer .button-row {
    dock: none;
}
.modal-action-bar {
    dock: bottom;
    width: 100%;
    margin-top: 1;
    height: auto;
}
.modal-footer .modal-action-bar {
    dock: none;
}
.modal-action-bar.modal-action-flex {
    layout: horizontal;
    align: left middle;
}
.modal-action-slot {
    width: auto;
    height: auto;
    align: left middle;
}
.modal-action-left {
    width: auto;
    align: left middle;
}
.modal-action-center {
    width: 1fr;
    align: center middle;
}
.modal-action-right {
    width: auto;
    align: right middle;
}
.modal-action-spacer {
    width: 1fr;
    height: 1;
}
.modal-action-left Button {
    min-width: 0;
    margin-right: 1;
}
.modal-action-center Button {
    min-width: 0;
    margin: 0 1;
}
.modal-action-right Button {
    min-width: 0;
    margin-left: 1;
}
Button.hidden {
    display: none;
}
.modal-busy-banner {
    width: 100%;
    height: auto;
    padding: 0 1;
    margin-top: 0;
    margin-bottom: 0;
    border: solid $primary;
    color: $primary;
    background: $surface;
}
.modal-busy-banner.hidden {
    display: none;
}
"""


class ModalActionBar(Horizontal):
    """Structured modal footer action bar with left, center, and right slots.

    Parameters
    ----------
    left : Sequence[Widget], optional
        Dismiss and help actions aligned to the left (e.g., Cancel, Close, Help).
    center : Sequence[Widget], optional
        Secondary or utility actions positioned in the center.
    right : Sequence[Widget], optional
        Primary and destructive actions aligned to the right.
    grid : bool, optional
        When True, yield ``(*left, *center, *right)`` as direct children so
        existing CSS grid rules on ``.button-row`` / custom footer classes
        reflow buttons across columns without clipping. When False (default),
        compose a two-zone or three-zone horizontal flex layout with a flexible
        spacer between left and right zones.
    name : str | None, optional
        Optional widget name.
    id : str | None, optional
        Optional widget ID.
    classes : str | None, optional
        Optional extra CSS classes appended to ``button-row modal-action-bar``.
    disabled : bool, optional
        Whether the container starts disabled.
    """

    def __init__(
        self,
        *,
        left: Sequence[Widget] = (),
        center: Sequence[Widget] = (),
        right: Sequence[Widget] = (),
        grid: bool = False,
        name: str | None = None,
        id: str | None = None,
        classes: str | None = None,
        disabled: bool = False,
    ) -> None:
        base_classes = [
            "button-row",
            "modal-action-bar",
            "modal-action-grid" if grid else "modal-action-flex",
        ]
        if classes:
            for token in classes.split():
                if token not in base_classes:
                    base_classes.append(token)
        super().__init__(
            name=name,
            id=id,
            classes=" ".join(base_classes),
            disabled=disabled,
        )
        self._left_widgets: tuple[Widget, ...] = tuple(left)
        self._center_widgets: tuple[Widget, ...] = tuple(center)
        self._right_widgets: tuple[Widget, ...] = tuple(right)
        self._grid_mode: bool = grid

    def compose(self) -> ComposeResult:
        """Yield structured left, center, and right action slots."""
        if self._grid_mode:
            yield from self._left_widgets
            yield from self._center_widgets
            yield from self._right_widgets
            return

        if self._left_widgets:
            yield Horizontal(
                *self._left_widgets,
                classes="modal-action-slot modal-action-left",
            )
        if self._center_widgets:
            yield Horizontal(
                *self._center_widgets,
                classes="modal-action-slot modal-action-center",
            )
        elif self._left_widgets and self._right_widgets:
            yield Static("", classes="modal-action-spacer")
        if self._right_widgets:
            yield Horizontal(
                *self._right_widgets,
                classes="modal-action-slot modal-action-right",
            )


class ModalBox(Vertical):
    """Modal outer container that forwards scroll helpers to an inner ``.modal-body``."""

    _explicit_scroll_seq: int = 0

    def _guard_explicit_scroll(
        self,
        targets: list[Widget],
        reapply: Any,
    ) -> None:
        """Cancel stale deferred initial-focus animations that fire after an explicit un-animated scroll."""
        self._explicit_scroll_seq += 1
        seq = self._explicit_scroll_seq

        def _make_checker(remaining: int) -> Any:
            def _check_and_reapply() -> None:
                if seq != self._explicit_scroll_seq or not self.is_mounted:
                    return
                animator = self.app.animator
                animated = [
                    t
                    for t in targets
                    if t.is_mounted
                    and (
                        animator.is_being_animated(t, "scroll_y")
                        or animator.is_being_animated(t, "scroll_x")
                    )
                ]
                if animated:
                    for t in animated:
                        t.scroll_to(
                            x=t.scroll_x,
                            y=t.scroll_y,
                            animate=False,
                            immediate=True,
                        )
                    reapply()
                if remaining > 1:
                    self.call_after_refresh(_make_checker(remaining - 1))

            return _check_and_reapply

        self.call_after_refresh(_make_checker(3))

    def _body_scroll_target(self, widget: Widget | None = None) -> Widget | None:
        """Return inner scrollable ``.modal-body`` when outer box itself does not scroll.

        Parameters
        ----------
        widget : Optional[Widget], optional
            Target descendant widget being scrolled into view.

        Returns
        -------
        Optional[Widget]
            Matching ``.modal-body`` container if separated, otherwise ``None``.
        """
        if self.max_scroll_y > 0:
            return None
        if widget is not None:
            for anc in widget.ancestors:
                if anc is self:
                    break
                if isinstance(anc, Widget) and "modal-body" in anc.classes:
                    return anc
        bodies = list(self.query(".modal-body"))
        for body in bodies:
            if body.display and all(anc.display for anc in body.ancestors):
                return body
        if bodies:
            return bodies[0]
        try:
            return self.query_one(".modal-body", Widget)
        except NoMatches:
            return None

    def scroll_to_widget(self, widget: Widget, *args: Any, **kwargs: Any) -> bool:
        """Scroll inner ``.modal-body`` to bring ``widget`` into view when separated.

        Parameters
        ----------
        widget : Widget
            Descendant widget to scroll into view.
        *args : Any
            Positional arguments forwarded to ``Widget.scroll_to_widget``.
        **kwargs : Any
            Keyword arguments forwarded to ``Widget.scroll_to_widget``.

        Returns
        -------
        bool
            True if scrolling was scheduled or performed.
        """
        is_unanimated = kwargs.get("animate") is False
        if is_unanimated and "immediate" not in kwargs:
            kwargs["immediate"] = True
        target = self._body_scroll_target(widget)
        if target is not None:
            res = target.scroll_to_widget(widget, *args, **kwargs)
            if is_unanimated:
                self._guard_explicit_scroll(
                    [target],
                    lambda: target.scroll_to_widget(widget, *args, **kwargs),
                )
            return res
        res = super().scroll_to_widget(widget, *args, **kwargs)
        if is_unanimated:
            self._guard_explicit_scroll(
                [self],
                lambda: ModalBox.scroll_to_widget(self, widget, *args, **kwargs),
            )
        return res

    def scroll_home(self, *args: Any, **kwargs: Any) -> None:
        """Scroll inner ``.modal-body`` to top when separated from pinned footer.

        Parameters
        ----------
        *args : Any
            Positional arguments forwarded to ``Widget.scroll_home``.
        **kwargs : Any
            Keyword arguments forwarded to ``Widget.scroll_home``.
        """
        is_unanimated = kwargs.get("animate") is False
        if is_unanimated and "immediate" not in kwargs:
            kwargs["immediate"] = True
        bodies = list(self.query(".modal-body"))
        if self.max_scroll_y <= 0 and bodies:
            for body in bodies:
                body.scroll_home(*args, **kwargs)
            if is_unanimated:
                self._guard_explicit_scroll(
                    bodies,
                    lambda: [
                        b.scroll_home(*args, **kwargs) for b in bodies if b.is_mounted
                    ],
                )
            return
        super().scroll_home(*args, **kwargs)
        if is_unanimated:
            self._guard_explicit_scroll(
                [self],
                lambda: Vertical.scroll_home(self, *args, **kwargs),
            )


class ResponsiveLayoutMixin:
    """Toggle ``narrow`` and ``compact`` classes across responsive breakpoints."""

    NARROW_WIDTH_BREAKPOINT: ClassVar[int] = 80
    COMPACT_WIDTH_BREAKPOINT: ClassVar[int] = 100
    COMPACT_HEIGHT_BREAKPOINT: ClassVar[int] = 30

    def _resolve_viewport_height(self, height: int | None = None) -> int:
        """Resolve effective viewport height from argument or mounted widget size.

        Parameters
        ----------
        height : Optional[int], optional
            Explicit viewport height in rows when known.

        Returns
        -------
        int
            Effective positive terminal height in rows.
        """
        if height is not None and height > 0:
            return height
        size = getattr(self, "size", None)
        size_height = getattr(size, "height", 0)
        if isinstance(size_height, int) and size_height > 0:
            return size_height
        app = getattr(self, "app", None)
        app_size = getattr(app, "size", None)
        app_height = getattr(app_size, "height", 0)
        if isinstance(app_height, int) and app_height > 0:
            return app_height
        return 24

    def _update_layout(self, width: int, height: int | None = None) -> None:
        """Update layout classes based on viewport width and height breakpoints.

        Parameters
        ----------
        width : int
            Current viewport width in columns.
        height : Optional[int], optional
            Current viewport height in rows.
        """
        effective_height = self._resolve_viewport_height(height)
        add_class = getattr(self, "add_class")
        remove_class = getattr(self, "remove_class")
        if width < self.NARROW_WIDTH_BREAKPOINT:
            add_class("narrow")
        else:
            remove_class("narrow")

        if (
            width <= self.COMPACT_WIDTH_BREAKPOINT
            or effective_height <= self.COMPACT_HEIGHT_BREAKPOINT
        ):
            add_class("compact")
        else:
            remove_class("compact")

    def on_resize(self, event: events.Resize) -> None:
        """Handle viewport resize event across width and height dimensions.

        Parameters
        ----------
        event : events.Resize
            Textual resize event carrying updated terminal dimensions.
        """
        try:
            self._update_layout(event.size.width, event.size.height)
        except TypeError:
            self._update_layout(event.size.width)


class ResponsiveModalScreen(
    ResponsiveLayoutMixin, A11yMixin, ModalScreen[ScreenResultType]
):
    """Shared responsive, accessible modal base screen composing ``Screen.CSS``."""

    CSS: ClassVar[str] = BASE_MODAL_CSS
    MODAL_CSS: ClassVar[str] = ""
    SAFE_INITIAL_FOCUS: ClassVar[str | tuple[str, ...] | None] = None
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "dismiss", "Close dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]
    _watched_toggle_values: dict[str, bool] | None = None
    _pending_watched_toggle_events: dict[str, deque[bool]] | None = None
    _in_watched_toggle_dispatch: bool = False
    _busy_stack: list[dict[str, Any]] | None = None

    @property
    def is_busy(self) -> bool:
        """Return True while one or more modal busy-state frames are active."""
        stack = getattr(self, "_busy_stack", None)
        return bool(stack)

    def _is_active_modal(self) -> bool:
        """Return True when this modal screen is attached to an active app screen stack."""
        return bool(self.is_attached)

    def dispatch_to_ui(
        self,
        func: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> bool:
        """Invoke ``func`` safely on the Textual main thread when this modal is mounted.

        Never mutates widgets or announces directly from a background worker thread;
        if the modal has unmounted or the app loop is unavailable, the callback is
        silently ignored and ``False`` is returned.
        """
        if not self._is_active_modal():
            return False

        try:
            app_obj = getattr(self, "app", None)
        except (AppError, ScreenError, RuntimeError, LookupError):
            return False
        if app_obj is None:
            return False

        thread_id = getattr(app_obj, "_thread_id", None)
        if isinstance(thread_id, int) and thread_id == threading.get_ident():
            if not self._is_active_modal():
                return False
            func(*args, **kwargs)
            return True

        call_from_thread = getattr(app_obj, "call_from_thread", None)
        if not callable(call_from_thread):
            return False

        def _guarded() -> None:
            if not self._is_active_modal():
                return
            func(*args, **kwargs)

        try:
            call_from_thread(_guarded)
            return True
        except (AppError, ScreenError, RuntimeError, LookupError):
            return False

    def _update_busy_banner(
        self,
        banner_selector: str | None,
        message: str,
        *,
        visible: bool,
        toggle_visibility: bool = True,
    ) -> None:
        """Update an optional inline busy banner widget without raising on unmount."""
        if not banner_selector or not self._is_active_modal():
            return
        with contextlib.suppress(NoMatches, QueryError, AppError, ScreenError):
            banner = self.query_one(banner_selector, Static)
            banner.update(message)
            if toggle_visibility:
                if visible and message:
                    banner.remove_class("hidden")
                else:
                    banner.add_class("hidden")

    def set_busy(
        self,
        busy: bool,
        *,
        message: str = "",
        disable_selectors: Sequence[str] = (),
        loading_selectors: Sequence[str] = (),
        banner_selector: str | None = None,
        toggle_banner_visibility: bool = True,
        announce_message: str | None = None,
        announce_priority: str = "polite",
        token: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Toggle modal busy state, disabling controls, activating loading indicators, and updating an inline banner.

        Supports nested calls via an internal busy stack so inner operations do not
        prematurely re-enable controls or clear indicators owned by an outer operation.
        """
        stack: list[dict[str, Any]] | None = getattr(self, "_busy_stack", None)
        if stack is None:
            stack = []
            self._busy_stack = stack

        if busy:
            prev_disabled: dict[str, bool] = {}
            prev_loading: dict[str, bool] = {}

            if self._is_active_modal():
                for selector in disable_selectors:
                    with contextlib.suppress(
                        NoMatches, QueryError, AppError, ScreenError
                    ):
                        widget = self.query_one(selector, Widget)
                        prev_disabled[selector] = bool(widget.disabled)
                        widget.disabled = True
                for selector in loading_selectors:
                    with contextlib.suppress(
                        NoMatches, QueryError, AppError, ScreenError
                    ):
                        widget = self.query_one(selector, Widget)
                        prev_loading[selector] = bool(widget.loading)
                        widget.loading = True

            frame: dict[str, Any] = {
                "message": message,
                "disable_selectors": tuple(disable_selectors),
                "loading_selectors": tuple(loading_selectors),
                "prev_disabled": prev_disabled,
                "prev_loading": prev_loading,
                "banner_selector": banner_selector,
                "toggle_banner_visibility": toggle_banner_visibility,
            }
            stack.append(frame)

            if banner_selector and message:
                self._update_busy_banner(
                    banner_selector,
                    message,
                    visible=True,
                    toggle_visibility=toggle_banner_visibility,
                )

            announcement = message if announce_message is None else announce_message
            if announcement and self._is_active_modal():
                self.announce(announcement, priority=announce_priority)

            return frame

        popped: dict[str, Any] | None = None
        if token is not None and token in stack:
            stack.remove(token)
            popped = token
        elif stack:
            popped = stack.pop()

        if not self._is_active_modal():
            return None

        active_disabled = {
            sel for entry in stack for sel in entry.get("disable_selectors", ())
        }
        active_loading = {
            sel for entry in stack for sel in entry.get("loading_selectors", ())
        }

        restore_disabled = (
            popped.get("disable_selectors", ())
            if popped is not None
            else tuple(disable_selectors)
        )
        prev_disabled_map: dict[str, bool] = (
            popped.get("prev_disabled", {}) if popped is not None else {}
        )
        for selector in restore_disabled:
            if selector in active_disabled:
                continue
            with contextlib.suppress(NoMatches, QueryError, AppError, ScreenError):
                widget = self.query_one(selector, Widget)
                widget.disabled = prev_disabled_map.get(selector, False)

        restore_loading = (
            popped.get("loading_selectors", ())
            if popped is not None
            else tuple(loading_selectors)
        )
        prev_loading_map: dict[str, bool] = (
            popped.get("prev_loading", {}) if popped is not None else {}
        )
        for selector in restore_loading:
            if selector in active_loading:
                continue
            with contextlib.suppress(NoMatches, QueryError, AppError, ScreenError):
                widget = self.query_one(selector, Widget)
                was_loading = bool(widget.loading)
                new_loading = prev_loading_map.get(selector, False)
                widget.loading = new_loading
                if was_loading and not new_loading and isinstance(widget, DataTable):
                    clear_caches = getattr(widget, "_clear_caches", None)
                    if callable(clear_caches):
                        clear_caches()
                    setattr(widget, "_require_update_dimensions", True)
                    widget.refresh(layout=True)

        target_banner = (
            popped.get("banner_selector") if popped is not None else banner_selector
        )
        target_toggle = (
            bool(popped.get("toggle_banner_visibility", True))
            if popped is not None
            else toggle_banner_visibility
        )
        if target_banner:
            outer_msg = ""
            for entry in reversed(stack):
                if entry.get("banner_selector") == target_banner and entry.get(
                    "message"
                ):
                    outer_msg = str(entry["message"])
                    break
            if outer_msg:
                self._update_busy_banner(
                    target_banner,
                    outer_msg,
                    visible=True,
                    toggle_visibility=target_toggle,
                )
            elif target_toggle:
                self._update_busy_banner(
                    target_banner,
                    "",
                    visible=False,
                    toggle_visibility=True,
                )

        return None

    @asynccontextmanager
    async def busy_state(
        self,
        message: str = "",
        *,
        disable_selectors: Sequence[str] = (),
        loading_selectors: Sequence[str] = (),
        banner_selector: str | None = None,
        toggle_banner_visibility: bool = True,
        announce_message: str | None = None,
        announce_priority: str = "polite",
    ) -> AsyncGenerator[None, None]:
        """Async context manager that activates modal busy state and always restores controls."""
        frame = self.set_busy(
            True,
            message=message,
            disable_selectors=disable_selectors,
            loading_selectors=loading_selectors,
            banner_selector=banner_selector,
            toggle_banner_visibility=toggle_banner_visibility,
            announce_message=announce_message,
            announce_priority=announce_priority,
        )
        try:
            yield
        finally:
            self.set_busy(
                False,
                disable_selectors=disable_selectors,
                loading_selectors=loading_selectors,
                banner_selector=banner_selector,
                toggle_banner_visibility=toggle_banner_visibility,
                token=frame,
            )

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """Compose ``BASE_MODAL_CSS`` and subclass ``MODAL_CSS`` into ``Screen.CSS``.

        Parameters
        ----------
        **kwargs : Any
            Keyword arguments forwarded to superclass ``__init_subclass__``.
        """
        if "CSS" not in cls.__dict__:
            parts = [BASE_MODAL_CSS.replace("ResponsiveModalScreen", cls.__name__, 1)]
            for base in reversed(cls.__mro__):
                if issubclass(base, ResponsiveModalScreen):
                    delta = base.__dict__.get("MODAL_CSS", "")
                    if delta:
                        parts.append(delta)
            cls.CSS = "\n".join(parts)

        inherited_handlers = {
            method
            for base in cls.__mro__[1:]
            for entries in base.__dict__.get("_decorated_handlers", {}).values()
            for method, _ in entries
        }
        cls_handlers = cls.__dict__.get("_decorated_handlers", {})
        for base in cls.__mro__[1:]:
            if "_decorated_handlers" in base.__dict__:
                continue
            for attr_name, value in base.__dict__.items():
                if (
                    callable(value)
                    and hasattr(value, "_textual_on")
                    and getattr(cls, attr_name, None) is value
                    and value not in inherited_handlers
                ):
                    for message_type, selectors in getattr(value, "_textual_on"):
                        cls_handlers.setdefault(message_type, []).append(
                            (value, selectors)
                        )
                    inherited_handlers.add(value)

        super().__init_subclass__(**kwargs)

    def _resolve_initial_focus_target(self) -> Widget | None:
        """Return the first mounted, visible, focusable widget in ``SAFE_INITIAL_FOCUS``.

        When a selector matches an empty ``DataTable`` and additional fallback
        selectors are configured, falls through to the next selector so empty
        review tables safely focus Cancel instead.
        """
        raw = self.SAFE_INITIAL_FOCUS
        if not raw:
            return None
        selectors = (raw,) if isinstance(raw, str) else tuple(raw)
        for idx, selector in enumerate(selectors):
            has_fallback = idx < len(selectors) - 1
            try:
                widget = self.query_one(selector, Widget)
            except (NoMatches, QueryError, AppError, ScreenError):
                continue
            if not widget.display or widget.disabled or not widget.can_focus:
                continue
            if has_fallback and isinstance(widget, DataTable) and widget.row_count == 0:
                continue
            return widget
        return None

    def _apply_safe_initial_focus(self) -> Widget | None:
        """Focus the declared safe initial focus target when available."""
        target = self._resolve_initial_focus_target()
        if target is None:
            return None
        try:
            target.focus()
        except (AppError, ScreenError):
            return None
        return target

    def on_mount(self) -> None:
        """Apply responsive layout breakpoint classes and safe initial focus on mount."""
        self._update_layout(self.size.width, self.size.height)
        self._apply_safe_initial_focus()

    def _watch_toggle_control(
        self,
        control: Any,
        event_handler: Callable[[Any], None],
    ) -> None:
        """Watch a ``Checkbox``, ``Switch``, or ``LabeledSwitch`` value synchronously."""
        target = getattr(control, "switch", control)
        control_id = getattr(target, "id", None) or getattr(control, "id", None)
        changed_cls = getattr(type(target), "Changed", None)
        if not isinstance(control_id, str) or not control_id or changed_cls is None:
            return

        values: dict[str, bool] | None = getattr(self, "_watched_toggle_values", None)
        if values is None:
            values = {}
            self._watched_toggle_values = values
        pending: dict[str, deque[bool]] | None = getattr(
            self, "_pending_watched_toggle_events", None
        )
        if pending is None:
            pending = {}
            self._pending_watched_toggle_events = pending

        values[control_id] = bool(getattr(target, "value", False))

        def _on_watched_value(new_value: object) -> None:
            val = bool(new_value)
            cur_values: dict[str, bool] | None = getattr(
                self, "_watched_toggle_values", None
            )
            if cur_values is None:
                return
            if not self.is_mounted:
                cur_values[control_id] = val
                return
            prevented = getattr(target, "_prevent_message_types", ())
            if changed_cls in prevented:
                cur_values[control_id] = val
                return
            if cur_values.get(control_id) == val:
                return
            cur_values[control_id] = val
            cur_pending: dict[str, deque[bool]] | None = getattr(
                self, "_pending_watched_toggle_events", None
            )
            if cur_pending is not None:
                cur_pending.setdefault(control_id, deque()).append(val)
            prev_flag = bool(getattr(self, "_in_watched_toggle_dispatch", False))
            self._in_watched_toggle_dispatch = True
            try:
                event_handler(changed_cls(target, val))
            finally:
                self._in_watched_toggle_dispatch = prev_flag

        self.watch(target, "value", _on_watched_value, init=False)

    def _should_skip_bubbled_toggle_event(self, event: Any) -> bool:
        """Return True if a bubbled ``Changed`` event was already dispatched synchronously."""
        if getattr(self, "_in_watched_toggle_dispatch", False):
            return False
        widget = (
            getattr(event, "checkbox", None)
            or getattr(event, "switch", None)
            or getattr(event, "control", None)
        )
        control_id = getattr(widget, "id", None) or getattr(
            getattr(event, "control", None), "id", None
        )
        if not isinstance(control_id, str) or not control_id:
            return False
        val = bool(getattr(event, "value", False))
        pending: dict[str, deque[bool]] | None = getattr(
            self, "_pending_watched_toggle_events", None
        )
        if pending is not None:
            queue = pending.get(control_id)
            if queue:
                if queue[0] == val:
                    queue.popleft()
                    return True
                queue.clear()
        values: dict[str, bool] | None = getattr(self, "_watched_toggle_values", None)
        if values is not None:
            values[control_id] = val
        return False
