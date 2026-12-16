# Accessibility

Sortify aims to make its terminal user interface (TUI) and documentation usable with keyboard-only workflows and assistive technologies, guided by WCAG 2.1 principles.

## Terminal UI Accessibility Features

Shared accessibility support lives in `smart_autosorter/ui/a11y.py` (`A11yMixin` and `inspect_tui_component`) and is applied across screens and modal dialogs:

- **Screen-reader announcements and status live region**: Interactive actions call `announce()` to log sanitized messages and update the visual status region so terminal screen readers can track state changes without exposing secrets or home paths.
- **Opt-in spoken announcements**: Set `SPEAK_ANNOUNCEMENTS=true` in Settings (or configuration) to speak status updates aloud using native OS speech binaries (`say` on macOS, `spd-say` or `say` on Linux), with automatic fallback to the visual status region on Windows or headless environments.
- **Single-character keyboard shortcut gating (WCAG 2.1.4)**: Single-character shortcuts are automatically suppressed while text inputs or select controls hold focus, and can be disabled globally via `ENABLE_CHARACTER_KEY_SHORTCUTS=false`.
- **Keyboard navigation and modal dismissal**: Every modal dialog binds `Esc` to close or cancel, and pressing `?` or `F1` opens the in-app shortcut cheat sheet or contextual offline help. See [docs/keyboard_shortcuts.md](docs/keyboard_shortcuts.md) for the full list of key bindings.
- **Semantic headings and labeled controls**: Screens and modals use structured `Heading` levels (`h1` without hierarchy gaps) and require explicit labels or tooltips on interactive controls (`Input`, `Button`, `Select`, `Switch`, `Tree`, `Log`, and `DensitySlider`).

## Automated Accessibility Checks

Sortify runs a headless accessibility audit across all registered TUI screens and modals in CI and pre-commit hooks:

```bash
uv run python -m smart_autosorter.ui.catalog --audit-only
```

The audit verifies control labels, `Esc` bindings on modals, single-character shortcut gating, screen-reader announcement hooks, visual status region availability, and heading hierarchy.

## Reporting Accessibility Issues

If you encounter an accessibility barrier in Sortify or its documentation, please report it:

- Open an issue at [https://github.com/fderuiter/sortify/issues](https://github.com/fderuiter/sortify/issues) with the details below.
- For general accessibility questions or suggestions, start a thread in [GitHub Discussions](https://github.com/fderuiter/sortify/discussions).

When reporting an issue, please include:

- Operating system and terminal emulator (and terminal dimensions, if relevant)
- Assistive technology or screen reader in use (if applicable)
- The Sortify screen, modal, or documentation page affected
- Steps to reproduce and the expected behavior
