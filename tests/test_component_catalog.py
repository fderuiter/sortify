"""Automated unit tests for Component Catalog CLI and accessibility gate."""

import pytest

from smart_autosorter.ui.a11y import A11yViolation
from smart_autosorter.ui.catalog import get_catalog_registry, main


def test_catalog_registry_structure():
    """Verify CATALOG_REGISTRY defines active TUI screens and modals with required fields."""
    registry = get_catalog_registry()
    assert len(registry) >= 20

    comp_ids = [c["id"] for c in registry]
    assert "autosorter_tui" in comp_ids
    assert "rename_modal" in comp_ids
    assert "settings_modal" in comp_ids
    assert "wizard_modal" in comp_ids
    assert "command_palette_modal" in comp_ids
    assert "sample_playground_modal" in comp_ids
    assert "cro_forensic_modal" in comp_ids

    for entry in registry:
        assert "id" in entry
        assert "name" in entry
        assert "category" in entry
        assert "description" in entry
        assert "factory" in entry
        assert callable(entry["factory"])


def test_catalog_cli_list(capsys):
    """Verify --list flag prints registered components and exits with 0."""
    code = main(["--list"])
    assert code == 0
    captured = capsys.readouterr()
    assert "Registered Textual TUI Component Catalog" in captured.out
    assert "autosorter_tui" in captured.out
    assert "rename_modal" in captured.out


@pytest.mark.slow
def test_catalog_cli_audit_only_all():
    """Verify --audit-only scans all registered TUI components without exceptions and passes."""
    code = main(["--audit-only"])
    assert code == 0


def test_catalog_cli_audit_only_autosorter_tui():
    """Verify --audit-only --component autosorter_tui scans the root TUI screen directly."""
    code = main(["--audit-only", "--component", "autosorter_tui"])
    assert code == 0


def test_catalog_cli_audit_only_single_component():
    """Verify --audit-only --component <id> scans specified component."""
    code = main(["--audit-only", "--component", "rename_modal"])
    assert code == 0


def test_catalog_cli_audit_only_unknown_component(capsys):
    """Verify --audit-only with unknown component returns exit code 1."""
    code = main(["--audit-only", "--component", "invalid_modal_xyz"])
    assert code == 1
    captured = capsys.readouterr()
    assert (
        "Unknown component identifier" in captured.err
        or "Unknown component identifier" in captured.out
    )


def test_catalog_audit_detects_accessibility_violations(monkeypatch):
    """Verify --audit-only returns exit code 1 when accessibility violations are detected."""
    fake_violation = A11yViolation(
        rule_id="A11Y001_MISSING_LABEL",
        component_id="rename_modal",
        component_name="RenameModal",
        viewport_name="terminal",
        viewport_width=80,
        locator="btn-submit",
        message="Button lacks explicit tooltip or label",
    )

    def mock_inspect(component):
        return [fake_violation]

    monkeypatch.setattr(
        "smart_autosorter.ui.catalog.inspect_tui_component", mock_inspect
    )

    code = main(["--audit-only", "--component", "rename_modal"])
    assert code == 1


def test_unlabeled_input_triggers_missing_label_violation():
    """Verify Input controls with value but no label/tooltip/placeholder trigger A11Y001_MISSING_LABEL."""
    from textual.app import App
    from textual.screen import ModalScreen
    from textual.widgets import Input

    from smart_autosorter.ui.a11y import A11yMixin

    class UnlabeledInputModal(A11yMixin, ModalScreen[None]):
        def compose(self):
            yield Input(value="sample_val", id="unlabeled-inp")

    app = App()

    async def _run():
        async with app.run_test() as pilot:
            modal = UnlabeledInputModal()
            app.push_screen(modal)
            await pilot.pause(0.01)
            result = modal.audit_a11y_compliance()
            missing_labels = [
                v
                for v in result.get("violations", [])
                if v.get("rule") == "A11Y001_MISSING_LABEL"
                and v.get("widget_id") == "unlabeled-inp"
            ]
            assert len(missing_labels) == 1
            assert (
                "lacks explicit tooltip or accessible text label"
                in missing_labels[0]["message"]
            )

    import asyncio

    asyncio.run(_run())


def test_select_prompt_satisfies_accessible_label():
    """Verify Select controls with prompt attribute satisfy accessible label validation."""
    from textual.app import App
    from textual.screen import ModalScreen
    from textual.widgets import Select

    from smart_autosorter.ui.a11y import A11yMixin

    class PromptSelectModal(A11yMixin, ModalScreen[None]):
        def compose(self):
            yield Select(
                [("Opt 1", "1")], prompt="Choose an option...", id="prompt-select"
            )

    app = App()

    async def _run():
        async with app.run_test() as pilot:
            modal = PromptSelectModal()
            app.push_screen(modal)
            await pilot.pause(0.01)
            result = modal.audit_a11y_compliance()
            missing_labels = [
                v
                for v in result.get("violations", [])
                if v.get("rule") == "A11Y001_MISSING_LABEL"
                and v.get("widget_id") == "prompt-select"
            ]
            assert len(missing_labels) == 0

    import asyncio

    asyncio.run(_run())


def test_extraction_preview_input_threshold_accessible_attributes():
    """Verify preview-input-threshold widget in ExtractionPreviewModal has explicit tooltip and label."""
    from textual.app import App
    from textual.widgets import Input

    from smart_autosorter.config import AppSettings
    from smart_autosorter.ui.modals.reports import ExtractionPreviewModal

    app = App()

    async def _run():
        async with app.run_test() as pilot:
            modal = ExtractionPreviewModal(
                "/tmp/nonexistent.pdf", settings=AppSettings()
            )
            app.push_screen(modal)
            await pilot.pause(0.01)
            inp = modal.query_one("#preview-input-threshold", Input)
            assert bool(getattr(inp, "tooltip", None)) is True
            assert (
                bool(getattr(inp, "label", None) or getattr(inp, "placeholder", None))
                is True
            )
            result = modal.audit_a11y_compliance()
            threshold_violations = [
                v
                for v in result.get("violations", [])
                if v.get("rule") == "A11Y001_MISSING_LABEL"
                and v.get("widget_id") == "preview-input-threshold"
            ]
            assert len(threshold_violations) == 0

    import asyncio

    asyncio.run(_run())


def test_catalog_audit_only_defaults_headless_keyring_backend_and_restores_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify --audit-only defaults PYTHON_KEYRING_BACKEND to fail.Keyring without probing OS keyrings and restores state."""
    import os

    import keyring
    import keyring.backend
    import keyring.core
    from keyring.backends.fail import Keyring as FailKeyring

    import smart_autosorter.ui.catalog as catalog_mod

    class ExplodingKeyring(keyring.backend.KeyringBackend):
        priority = 1

        def get_password(self, service: str, username: str) -> str | None:
            raise AssertionError("OS keyring must not be probed during --audit-only")

        def set_password(self, service: str, username: str, password: str) -> None:
            raise AssertionError("OS keyring must not be probed during --audit-only")

        def delete_password(self, service: str, username: str) -> None:
            raise AssertionError("OS keyring must not be probed during --audit-only")

    exploding = ExplodingKeyring()
    prev_backend = getattr(keyring.core, "_keyring_backend", None)
    monkeypatch.delenv("PYTHON_KEYRING_BACKEND", raising=False)
    keyring.set_keyring(exploding)

    observed_during_audit: dict[str, object] = {}

    async def fake_audit_async(target_components, settings):
        observed_during_audit["env"] = os.environ.get("PYTHON_KEYRING_BACKEND")
        observed_during_audit["backend"] = keyring.get_keyring()
        return len(target_components), []

    monkeypatch.setattr(catalog_mod, "_audit_components_async", fake_audit_async)
    try:
        rc = main(["--audit-only", "--component", "rename_modal"])
        assert rc == 0
        assert observed_during_audit["env"] == "keyring.backends.fail.Keyring"
        assert isinstance(observed_during_audit["backend"], FailKeyring)
        assert "PYTHON_KEYRING_BACKEND" not in os.environ
        assert keyring.get_keyring() is exploding
    finally:
        if prev_backend is not None:
            keyring.set_keyring(prev_backend)
        else:
            setattr(keyring.core, "_keyring_backend", None)


def test_catalog_audit_only_preserves_explicit_keyring_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify --audit-only preserves a non-empty caller-configured PYTHON_KEYRING_BACKEND."""
    import os

    import smart_autosorter.ui.catalog as catalog_mod

    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "custom.test.Keyring")
    observed_env: list[str | None] = []

    async def fake_audit_async(target_components, settings):
        observed_env.append(os.environ.get("PYTHON_KEYRING_BACKEND"))
        return len(target_components), []

    monkeypatch.setattr(catalog_mod, "_audit_components_async", fake_audit_async)
    rc = main(["--audit-only", "--component", "rename_modal"])
    assert rc == 0
    assert observed_env == ["custom.test.Keyring"]
    assert os.environ.get("PYTHON_KEYRING_BACKEND") == "custom.test.Keyring"


def test_catalog_parallel_sharding_preserves_deterministic_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify parallel _audit_components_async shards across workers and reassembles violations in deterministic registry order."""
    import asyncio

    import smart_autosorter.ui.catalog as catalog_mod

    subset = catalog_mod.CATALOG_REGISTRY[:4]

    def fake_worker(indexed_ids, _settings_filepath, _ai_consent):
        # Return results in reversed order within each shard to verify parent re-sorting
        out = []
        for idx, comp_id in reversed(indexed_ids):
            out.append(
                (
                    idx,
                    [
                        A11yViolation(
                            rule_id="A11Y_TEST",
                            component_id=comp_id,
                            component_name=comp_id,
                            viewport_name="terminal",
                            viewport_width=80,
                            locator=f"#{comp_id}",
                            message=f"synthetic violation {idx}",
                        )
                    ],
                )
            )
        return out

    class FakeExecutor:
        def __init__(self, max_workers: int, **_kwargs):
            self.max_workers = max_workers

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class FakeLoop:
        async def run_in_executor(self, _executor, fn, *args):
            return fn(*args)

    monkeypatch.setattr(catalog_mod, "ProcessPoolExecutor", FakeExecutor)
    monkeypatch.setattr(catalog_mod, "_audit_component_shard", fake_worker)
    monkeypatch.setattr(catalog_mod.asyncio, "get_running_loop", lambda: FakeLoop())
    monkeypatch.setattr(catalog_mod.os, "cpu_count", lambda: 4)

    count, violations = asyncio.run(
        catalog_mod._audit_components_async(
            subset, catalog_mod._build_default_settings()
        )
    )
    assert count == 4
    assert [v.component_id for v in violations] == [c["id"] for c in subset]
