"""Regression tests for lazy TUI modal, parser, and settings imports."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from typing import Any

import pytest


def _run_fresh_import_probe(import_stmt: str, prefixes: tuple[str, ...]) -> list[str]:
    """Run ``import_stmt`` in a fresh Python subprocess and return loaded modules matching ``prefixes``."""
    code = (
        "import json, sys\n"
        f"{import_stmt}\n"
        f"prefixes = {prefixes!r}\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules\n"
        "    if any(name == p or name.startswith(p + '.') for p in prefixes)\n"
        ")\n"
        "print(json.dumps(loaded))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_import_app_ui_defers_textual_and_heading() -> None:
    """Importing smart_autosorter.ui must load neither textual nor smart_autosorter.ui.heading while lazy exports still resolve."""
    loaded = _run_fresh_import_probe(
        "import smart_autosorter.ui",
        ("textual", "smart_autosorter.ui.heading"),
    )
    assert loaded == []

    code = (
        "import json\n"
        "import smart_autosorter.ui\n"
        "from smart_autosorter.ui import Heading, SemanticHeading, create_heading\n"
        "from smart_autosorter.ui import heading as heading_mod\n"
        "unknown_raised = False\n"
        "try:\n"
        "    _ = getattr(smart_autosorter.ui, 'NonExistentUIExportXYZ')\n"
        "except AttributeError:\n"
        "    unknown_raised = True\n"
        "print(json.dumps({\n"
        "    'all': list(smart_autosorter.ui.__all__),\n"
        "    'heading_match': Heading is heading_mod.Heading,\n"
        "    'semantic_match': SemanticHeading is heading_mod.SemanticHeading,\n"
        "    'create_match': create_heading is heading_mod.create_heading,\n"
        "    'unknown_raised': unknown_raised,\n"
        "}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload == {
        "all": ["Heading", "SemanticHeading", "create_heading"],
        "heading_match": True,
        "semantic_match": True,
        "create_match": True,
        "unknown_raised": True,
    }


def test_import_tui_loads_no_modals_pypdf_or_markdown_it() -> None:
    """Importing smart_autosorter.ui.tui in a fresh interpreter must not eagerly load modals, pypdf, or markdown_it."""
    loaded = _run_fresh_import_probe(
        "import smart_autosorter.ui.tui",
        ("smart_autosorter.ui.modals", "pypdf", "markdown_it"),
    )
    assert loaded == []


def test_import_shortcut_cheat_sheet_modal_loads_no_markdown_it() -> None:
    """Importing ShortcutCheatSheetModal must not eagerly load markdown_it."""
    loaded = _run_fresh_import_probe(
        "from smart_autosorter.ui.modals.help import ShortcutCheatSheetModal",
        ("markdown_it",),
    )
    assert loaded == []


def test_import_session_modal_loads_no_pydantic_settings_or_downloader() -> None:
    """Importing smart_autosorter.ui.modals.session must not eagerly pull smart_autosorter.config, pydantic_settings, or downloader."""
    loaded = _run_fresh_import_probe(
        "import smart_autosorter.ui.modals.session",
        (
            "smart_autosorter.config",
            "pydantic_settings",
            "smart_autosorter.core.downloader",
        ),
    )
    assert loaded == []


def test_extractor_module_has_no_top_level_pypdf_import() -> None:
    """smart_autosorter/core/extractor.py must not import pypdf at module top level."""
    import ast
    from pathlib import Path

    source = Path("smart_autosorter/core/extractor.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    top_level_imports: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level_imports.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.append(node.module)
    assert not any(
        mod == "pypdf" or mod.startswith("pypdf.") for mod in top_level_imports
    )


def test_tui_lazy_modal_reexports_resolve_and_unknown_raises() -> None:
    """All legacy re-exported modal symbols on smart_autosorter.ui.tui resolve lazily via __getattr__."""
    import smart_autosorter.ui.tui as tui_mod

    assert tui_mod._LAZY_MODAL_EXPORTS
    for symbol_name, module_name in tui_mod._LAZY_MODAL_EXPORTS.items():
        resolved = getattr(tui_mod, symbol_name)
        expected = getattr(importlib.import_module(module_name), symbol_name)
        assert resolved is expected

    with pytest.raises(AttributeError, match="has no attribute 'NonExistentModalXYZ'"):
        _ = getattr(tui_mod, "NonExistentModalXYZ")


def test_tui_lazy_reexport_in_fresh_subprocess() -> None:
    """Importing a single re-exported modal from smart_autosorter.ui.tui loads only that modal module."""
    code = (
        "import json, sys\n"
        "from smart_autosorter.ui.tui import WizardModal\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules\n"
        "    if name.startswith('smart_autosorter.ui.modals.')\n"
        ")\n"
        "print(json.dumps({'name': WizardModal.__name__, 'loaded': loaded}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["name"] == "WizardModal"
    assert "smart_autosorter.ui.modals.wizard" in payload["loaded"]
    assert "smart_autosorter.ui.modals.help" not in payload["loaded"]
    assert "smart_autosorter.ui.modals.session" not in payload["loaded"]


def test_is_screen_instance_avoids_importing_unloaded_modal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_is_screen_instance returns False without importing an unloaded modal module."""
    from smart_autosorter.ui.tui import _is_screen_instance

    fake_mod_name = "smart_autosorter.ui.modals._nonexistent_probe_modal"
    monkeypatch.delitem(sys.modules, fake_mod_name, raising=False)

    assert _is_screen_instance(object(), fake_mod_name, "FakeModal") is False
    assert fake_mod_name not in sys.modules

    class _DummyModal:
        pass

    dummy_module: Any = type(sys)(fake_mod_name)
    dummy_module.FakeModal = _DummyModal
    monkeypatch.setitem(sys.modules, fake_mod_name, dummy_module)

    assert _is_screen_instance(_DummyModal(), fake_mod_name, "FakeModal") is True
    assert _is_screen_instance(object(), fake_mod_name, "FakeModal") is False


def test_is_pypdf_not_decrypted_error_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_is_pypdf_not_decrypted_error checks loaded pypdf.errors without eager import."""
    import pypdf.errors

    from smart_autosorter.core.extractor import _is_pypdf_not_decrypted_error

    loaded_pypdf_errors = pypdf.errors

    with monkeypatch.context() as mp:
        mp.delitem(sys.modules, "pypdf.errors", raising=False)
        assert _is_pypdf_not_decrypted_error(ValueError("not pdf")) is False
        assert "pypdf.errors" not in sys.modules

    assert sys.modules.get("pypdf.errors") is loaded_pypdf_errors
    assert _is_pypdf_not_decrypted_error(
        loaded_pypdf_errors.FileNotDecryptedError("enc")
    )
    assert not _is_pypdf_not_decrypted_error(ValueError("other"))
