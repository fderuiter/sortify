"""TUI integration tests for direct OS open (o) and reveal (O) shortcuts."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
from textual.widgets import Input, Tree

from smart_autosorter.config import AppSettings
from smart_autosorter.core.os_launcher import LaunchResult
from smart_autosorter.ui.modals.command_palette import (
    DEFAULT_COMMAND_CATALOG,
    CommandPaletteModal,
)
from smart_autosorter.ui.modals.help import ShortcutCheatSheetModal
from smart_autosorter.ui.tui import AutoSorterTUI

pytestmark = pytest.mark.xdist_group(name="tui_tree_filters")


def _make_app(tmp_path: Path, *, char_shortcuts: bool = True) -> AutoSorterTUI:
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.ENABLE_CHARACTER_KEY_SHORTCUTS = char_shortcuts
    return AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)


def _focus_first_file_node(app: AutoSorterTUI) -> None:
    tree = app.query_one("#plan-tree", Tree)
    for folder_node in tree.root.children:
        folder_node.expand()
        for child in folder_node.children:
            if isinstance(child.data, dict) and child.data.get("is_file"):
                tree.move_cursor(child)
                app.active_tree_node = child
                tree.focus()
                return
    raise AssertionError("No file node found in plan tree")


@pytest.mark.anyio
async def test_vim_tree_o_opens_non_extractable_file_and_announces(
    tmp_path: Path,
) -> None:
    """Pressing 'o' on a focused non-extractable file invokes open_path_externally."""
    img = tmp_path / "diagram.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    app = _make_app(tmp_path)

    with patch(
        "smart_autosorter.core.os_launcher.open_path_externally",
        return_value=LaunchResult(
            ok=True,
            message="Opened 'diagram.png' in default application.",
            target_path=str(img),
        ),
    ) as mock_open:
        async with app.run_test(size=(110, 35)) as pilot:
            await pilot.pause()
            app.plan = {
                "Media": {
                    "diagram.png": {
                        "__type__": "file",
                        "filepath": f"{tmp_path}::diagram.png",
                        "target_filename": "diagram.png",
                        "category": "Media",
                    }
                }
            }
            app.rebuild_tree()
            await pilot.pause()
            _focus_first_file_node(app)
            await pilot.pause()

            with patch.object(app, "announce", wraps=app.announce) as spy_announce:
                await pilot.press("o")
                await pilot.pause()

            mock_open.assert_called_once_with(str(img.resolve()))
            announced = [call.args[0] for call in spy_announce.call_args_list]
            assert any("Opened 'diagram.png'" in msg for msg in announced)
            assert app.query_one("#plan-tree", Tree).has_focus


@pytest.mark.anyio
async def test_vim_tree_shift_o_reveals_focused_folder_and_file(
    tmp_path: Path,
) -> None:
    """Pressing 'O' on a focused folder or file invokes reveal_path_in_file_manager."""
    folder = tmp_path / "Archives"
    folder.mkdir()
    archive = tmp_path / "bundle.zip"
    archive.write_bytes(b"PK\x03\x04")
    app = _make_app(tmp_path)

    with patch(
        "smart_autosorter.core.os_launcher.reveal_path_in_file_manager",
        return_value=LaunchResult(
            ok=True,
            message="Revealed in file manager.",
            target_path=str(folder),
        ),
    ) as mock_reveal:
        async with app.run_test(size=(110, 35)) as pilot:
            await pilot.pause()
            app.plan = {
                "Archives": {
                    "bundle.zip": {
                        "__type__": "file",
                        "filepath": str(archive),
                        "target_filename": "bundle.zip",
                        "category": "Archives",
                    }
                }
            }
            app.rebuild_tree()
            await pilot.pause()

            tree = app.query_one("#plan-tree", Tree)
            folder_node = tree.root.children[0]
            tree.move_cursor(folder_node)
            app.active_tree_node = folder_node
            tree.focus()
            await pilot.pause()

            await pilot.press("O")
            await pilot.pause()
            mock_reveal.assert_called_once_with(str(folder.resolve()))


@pytest.mark.anyio
async def test_multi_selected_files_launch_only_single_target(tmp_path: Path) -> None:
    """Bulk multi-selection launches only a single resolved path, never multiple windows."""
    f1 = tmp_path / "first.png"
    f2 = tmp_path / "second.png"
    f1.write_bytes(b"1")
    f2.write_bytes(b"2")
    app = _make_app(tmp_path)

    with patch(
        "smart_autosorter.core.os_launcher.open_path_externally",
        return_value=LaunchResult(ok=True, message="Opened."),
    ) as mock_open:
        async with app.run_test(size=(110, 35)) as pilot:
            await pilot.pause()
            app.plan = {
                "Media": {
                    "first.png": {
                        "__type__": "file",
                        "filepath": str(f1),
                        "target_filename": "first.png",
                        "category": "Media",
                    },
                    "second.png": {
                        "__type__": "file",
                        "filepath": str(f2),
                        "target_filename": "second.png",
                        "category": "Media",
                    },
                }
            }
            app.rebuild_tree()
            await pilot.pause()
            app.selected_paths = {str(f1), str(f2)}
            tree = app.query_one("#plan-tree", Tree)
            tree.move_cursor(tree.root)
            app.active_tree_node = tree.root
            tree.focus()
            await pilot.pause()

            await pilot.press("o")
            await pilot.pause()

            assert mock_open.call_count == 1


@pytest.mark.anyio
async def test_shortcuts_gated_when_character_shortcuts_disabled_or_search_focused(
    tmp_path: Path,
) -> None:
    """o and O do not trigger launches when character shortcuts are disabled or search is focused."""
    sample = tmp_path / "photo.png"
    sample.write_bytes(b"png")
    app = _make_app(tmp_path, char_shortcuts=False)

    with (
        patch("smart_autosorter.core.os_launcher.open_path_externally") as mock_open,
        patch(
            "smart_autosorter.core.os_launcher.reveal_path_in_file_manager"
        ) as mock_reveal,
    ):
        async with app.run_test(size=(110, 35)) as pilot:
            await pilot.pause()
            app.plan = {
                "Media": {
                    "photo.png": {
                        "__type__": "file",
                        "filepath": str(sample),
                        "target_filename": "photo.png",
                        "category": "Media",
                    }
                }
            }
            app.rebuild_tree()
            await pilot.pause()
            _focus_first_file_node(app)
            await pilot.pause()

            # Character shortcuts disabled: o and O should be ignored
            await pilot.press("o")
            await pilot.press("O")
            await pilot.pause()
            mock_open.assert_not_called()
            mock_reveal.assert_not_called()

            # Re-enable character shortcuts, focus search input: typing o / O must type into search
            app.settings._settings_model.ENABLE_CHARACTER_KEY_SHORTCUTS = True
            search_inp = app.query_one("#tree-search-input", Input)
            search_inp.focus()
            await pilot.pause()
            await pilot.press("o", "O")
            await pilot.pause()
            mock_open.assert_not_called()
            mock_reveal.assert_not_called()
            assert "o" in search_inp.value.lower()


@pytest.mark.anyio
async def test_command_palette_executes_open_and_reveal_with_char_shortcuts_disabled(
    tmp_path: Path,
) -> None:
    """Command Palette dispatches Open File Externally and Reveal in File Manager even when single-char shortcuts are off."""
    sample = tmp_path / "clip.mp4"
    sample.write_bytes(b"mp4")
    app = _make_app(tmp_path, char_shortcuts=False)

    cmd_ids = {cmd.id: cmd for cmd in DEFAULT_COMMAND_CATALOG}
    assert "open_selected_file" in cmd_ids
    assert cmd_ids["open_selected_file"].title == "Open File Externally"
    assert "reveal_selected_file" in cmd_ids
    assert cmd_ids["reveal_selected_file"].title == "Reveal in File Manager"

    with (
        patch(
            "smart_autosorter.core.os_launcher.open_path_externally",
            return_value=LaunchResult(ok=True, message="Opened 'clip.mp4'."),
        ) as mock_open,
        patch(
            "smart_autosorter.core.os_launcher.reveal_path_in_file_manager",
            return_value=LaunchResult(ok=True, message="Revealed 'clip.mp4'."),
        ) as mock_reveal,
    ):
        async with app.run_test(size=(110, 35)) as pilot:
            await pilot.pause()
            app.plan = {
                "Media": {
                    "clip.mp4": {
                        "__type__": "file",
                        "filepath": str(sample),
                        "target_filename": "clip.mp4",
                        "category": "Media",
                    }
                }
            }
            app.rebuild_tree()
            await pilot.pause()
            _focus_first_file_node(app)
            await pilot.pause()

            # Execute Open File Externally via Command Palette
            app.action_open_command_palette()
            await pilot.pause()
            assert isinstance(app.screen, CommandPaletteModal)
            inp = app.screen.query_one("#palette-input", Input)
            inp.value = "Open File Externally"
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            mock_open.assert_called_once_with(str(sample.resolve()))

            # Execute Reveal in File Manager via Command Palette
            app.action_open_command_palette()
            await pilot.pause()
            assert isinstance(app.screen, CommandPaletteModal)
            inp = app.screen.query_one("#palette-input", Input)
            inp.value = "Reveal in File Manager"
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            mock_reveal.assert_called_once_with(str(sample.resolve()))


@pytest.mark.anyio
async def test_headless_error_announces_without_crashing(tmp_path: Path) -> None:
    """Headless launch failure announces error assertively and keeps TUI stable."""
    sample = tmp_path / "photo.png"
    sample.write_bytes(b"png")
    app = _make_app(tmp_path)

    with patch(
        "smart_autosorter.core.os_launcher.open_path_externally",
        return_value=LaunchResult(
            ok=False,
            error_code="headless_session",
            message="Cannot open file externally: no desktop session detected.",
        ),
    ):
        async with app.run_test(size=(110, 35)) as pilot:
            await pilot.pause()
            app.plan = {
                "Media": {
                    "photo.png": {
                        "__type__": "file",
                        "filepath": str(sample),
                        "target_filename": "photo.png",
                        "category": "Media",
                    }
                }
            }
            app.rebuild_tree()
            await pilot.pause()
            _focus_first_file_node(app)
            await pilot.pause()

            with patch.object(app, "announce", wraps=app.announce) as mock_announce:
                await pilot.press("o")
                await pilot.pause()

            mock_announce.assert_called_with(
                "Cannot open file externally: no desktop session detected.",
                priority="assertive",
            )
            assert app.query_one("#plan-tree", Tree).has_focus


@pytest.mark.anyio
async def test_shortcut_cheat_sheet_documents_open_and_reveal(tmp_path: Path) -> None:
    """ShortcutCheatSheetModal lists both o and O / Shift+O shortcuts."""
    app = _make_app(tmp_path)
    async with app.run_test(size=(110, 45)) as pilot:
        await pilot.pause()
        app.action_open_cheat_sheet(False)
        await pilot.pause()
        assert isinstance(app.screen, ShortcutCheatSheetModal)
        rendered = "\n".join(
            str(lbl.render()) for lbl in app.screen.query(".shortcut-row")
        )
        assert "Open focused file or folder in default OS app" in rendered
        assert "O / Shift+O" in rendered
        assert "Reveal focused file or folder in system file manager" in rendered


@pytest.mark.anyio
async def test_reveal_failure_announces_assertively(tmp_path: Path) -> None:
    """Pressing 'O' announces an assertive error when reveal_path_in_file_manager fails."""
    sample = tmp_path / "photo.png"
    sample.write_bytes(b"png")
    app = _make_app(tmp_path)

    with patch(
        "smart_autosorter.core.os_launcher.reveal_path_in_file_manager",
        return_value=LaunchResult(
            ok=False,
            error_code="launch_failed",
            message=(
                "Cannot reveal 'photo.png': D-Bus file manager reveal failed "
                "(ServiceUnknown). Fallback 'xdg-open' launcher was not found on PATH."
            ),
            target_path=str(sample),
        ),
    ):
        async with app.run_test(size=(110, 35)) as pilot:
            await pilot.pause()
            app.plan = {
                "Media": {
                    "photo.png": {
                        "__type__": "file",
                        "filepath": str(sample),
                        "target_filename": "photo.png",
                        "category": "Media",
                    }
                }
            }
            app.rebuild_tree()
            await pilot.pause()
            _focus_first_file_node(app)
            await pilot.pause()

            with patch.object(app, "announce", wraps=app.announce) as mock_announce:
                await pilot.press("O")
                await pilot.pause()

            mock_announce.assert_called_with(
                "Cannot reveal 'photo.png': D-Bus file manager reveal failed "
                "(ServiceUnknown). Fallback 'xdg-open' launcher was not found on PATH.",
                priority="assertive",
            )
            assert app.query_one("#plan-tree", Tree).has_focus
