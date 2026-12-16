"""Automated cold-start regression guards for CLI startup and help invocations."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

BLOCKED_HEAVY_MODULES: tuple[str, ...] = (
    "numpy",
    "pypdf",
    "cryptography",
    "keyring",
    "pydantic",
    "pydantic_settings",
)


def _find_blocked_modules(loaded_modules: list[str]) -> list[str]:
    """Return any loaded module names matching a blocked heavy top-level package."""
    hits: list[str] = []
    for mod in loaded_modules:
        root = mod.split(".", 1)[0]
        if root in BLOCKED_HEAVY_MODULES:
            hits.append(mod)
    return sorted(hits)


@pytest.mark.parametrize(
    "cli_args",
    [
        ["--help"],
        ["sort", "--help"],
        ["undo", "--help"],
        ["config", "--help"],
    ],
)
def test_cli_help_does_not_import_heavy_modules(cli_args: list[str]) -> None:
    """Running CLI --help paths in a fresh subprocess must not load heavy runtime libraries."""
    probe_script = (
        "import contextlib, io, json, sys\n"
        f"sys.argv = ['smart-autosorter', *{cli_args!r}]\n"
        "import smart_autosorter.main\n"
        "buf = io.StringIO()\n"
        "try:\n"
        "    with contextlib.redirect_stdout(buf):\n"
        "        smart_autosorter.main.main()\n"
        "except SystemExit as exc:\n"
        "    if exc.code != 0:\n"
        "        raise\n"
        "print(json.dumps({'help_len': len(buf.getvalue()), 'modules': sorted(sys.modules)}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_script],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout)
    assert payload["help_len"] > 0
    blocked_hits = _find_blocked_modules(payload["modules"])
    assert blocked_hits == [], (
        f"Heavy runtime modules were eagerly imported during {cli_args!r}: {blocked_hits}"
    )


def test_python_m_app_main_help_importtime_excludes_heavy_modules() -> None:
    """``python -X importtime -m smart_autosorter.main --help`` must exit 0 with zero heavy imports."""
    proc = subprocess.run(
        [sys.executable, "-X", "importtime", "-m", "smart_autosorter.main", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "usage:" in proc.stdout.lower()

    imported_names: list[str] = []
    for line in proc.stderr.splitlines():
        if "|" in line:
            mod_name = line.rsplit("|", 1)[-1].strip()
            if mod_name:
                imported_names.append(mod_name)

    blocked_hits = _find_blocked_modules(imported_names)
    assert blocked_hits == [], (
        f"Heavy modules appeared in -X importtime for --help: {blocked_hits}"
    )


def test_app_settings_non_interactive_works_without_importing_main() -> None:
    """AppSettings.NON_INTERACTIVE must live on smart_autosorter.config.AppSettings directly."""
    probe_script = (
        "import json, os, sys, tempfile\n"
        "from pathlib import Path\n"
        "os.environ.pop('NON_INTERACTIVE', None)\n"
        "from smart_autosorter.config import AppSettings\n"
        "assert 'smart_autosorter.main' not in sys.modules\n"
        "with tempfile.TemporaryDirectory() as tmp:\n"
        "    s = AppSettings(filepath=str(Path(tmp) / 'settings.json'))\n"
        "    initial = s.NON_INTERACTIVE\n"
        "    s.NON_INTERACTIVE = True\n"
        "    after_set = s.NON_INTERACTIVE\n"
        "    s.NON_INTERACTIVE = False\n"
        "    os.environ['NON_INTERACTIVE'] = 'true'\n"
        "    from_env = s.NON_INTERACTIVE\n"
        "    print(json.dumps({'initial': initial, 'after_set': after_set, 'from_env': from_env}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe_script],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    assert data == {"initial": False, "after_set": True, "from_env": True}


def test_cli_lazy_exports_remain_accessible() -> None:
    """Backward-compatible exports on smart_autosorter.cli, smart_autosorter.main, and subcommand modules remain resolvable."""
    import smart_autosorter.cli as cli_pkg
    import smart_autosorter.cli.model_cli as model_cli
    import smart_autosorter.cli.quarantine_cli as quarantine_cli
    import smart_autosorter.main as main_mod

    assert set(cli_pkg.__all__) == {
        "BatchOutcome",
        "EXIT_FAILURE",
        "EXIT_PARTIAL_SUCCESS",
        "EXIT_SUCCESS",
        "EXIT_USAGE_ERROR",
        "build_ledger_retry_hint",
        "register_cli_subcommands",
        "handle_cli_command",
        "json_default",
        "emit_cli_error",
        "resolve_batch_outcome",
    }
    assert callable(main_mod.build_parser)
    assert callable(main_mod.main)
    assert callable(main_mod._reroot_plan)
    assert callable(main_mod.format_plan_tree)
    assert main_mod.AppSettings.__name__ == "AppSettings"
    assert quarantine_cli.QuarantineInterceptorService.__name__ == (
        "QuarantineInterceptorService"
    )
    assert callable(quarantine_cli.acquire_services)
    assert callable(model_cli.is_onnxruntime_available)
    assert callable(model_cli.provision_model_cli)


def test_pruned_cli_lazy_exports_raise_attribute_error() -> None:
    """Removed unused lazy exports raise AttributeError while active seams remain intact."""
    import smart_autosorter.cli.ledger_cli as ledger_cli
    import smart_autosorter.cli.model_cli as model_cli
    import smart_autosorter.cli.quarantine_cli as quarantine_cli
    import smart_autosorter.cli.rules_cli as rules_cli

    assert not hasattr(rules_cli, "__getattr__")
    assert not hasattr(ledger_cli, "__getattr__")
    assert not hasattr(quarantine_cli, "_resolve_app_settings_cls")

    removed_exports = [
        (
            rules_cli,
            (
                "AppSettings",
                "normalize_folder_scope_key",
                "resolve_cli_settings_filepath",
                "ImportResult",
                "RuleConflict",
                "RuleConflictAnalyzer",
                "get_rule_importer",
                "build_starter_template_import_result",
                "build_starter_template_preview_rows",
                "export_active_rules",
                "get_starter_template_by_id",
                "get_starter_template_status",
                "get_starter_templates",
                "plan_rule_export",
            ),
        ),
        (
            ledger_cli,
            (
                "MoveLedger",
                "AuditExportError",
                "AppSettings",
            ),
        ),
        (
            quarantine_cli,
            (
                "TERMINAL_QUARANTINE_STATES",
                "UI_VISIBLE_QUARANTINE_STATES",
                "VALID_QUARANTINE_STATES",
                "AppSettings",
            ),
        ),
        (
            model_cli,
            (
                "get_ai_runtime_state",
                "inspect_local_model_bundle",
                "remove_local_model_bundle",
                "DownloaderError",
                "AppSettings",
            ),
        ),
    ]

    for mod, attr_names in removed_exports:
        for attr_name in attr_names:
            with pytest.raises(AttributeError):
                getattr(mod, attr_name)
