"""Unit and integration tests for WizardModal inline privacy card and accessibility announcements."""

import asyncio

import pytest
from textual.containers import Vertical
from textual.widgets import Label, Log, Switch

from app.config import AppSettings
from app.ui.a11y import inspect_tui_component
from app.ui.modals.wizard import PRIVACY_GUARANTEE_ANNOUNCEMENT, WizardModal
from app.ui.tui import AutoSorterTUI
from tests.conftest import settle_tui

pytestmark = pytest.mark.xdist_group(name="tui_onboarding_models")


def test_wizard_modal_privacy_card_structure_and_guarantees(tmp_path):
    """Verify WizardModal renders the inline privacy card directly above AI consent switch with all offline guarantees."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test() as pilot:
            modal = WizardModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.1)

            # Requirement 1: Privacy card container exists
            card = modal.query_one("#privacy-card", Vertical)
            assert card is not None
            assert "privacy-card" in card.classes
            assert card.can_focus is True

            # Verify card is positioned directly above the AI consent switch row
            modal_box = modal.query_one(".modal-box", Vertical)
            children = list(modal_box.children)
            card_idx = children.index(card)
            # Find switch row or switch
            sw_consent = modal.query_one("#switch-consent", Switch)
            # Switch parent is LabeledSwitch, which is a child of modal_box
            labeled_switch = sw_consent.parent
            sw_row_idx = children.index(labeled_switch)
            assert card_idx == sw_row_idx - 1, (
                "Privacy card must be directly above AI consent toggle"
            )

            # Requirement 2 & 3: Badge and offline guarantees
            badge = card.query_one("#privacy-badge", Label)
            assert badge is not None
            assert "[100% On-Device & Offline]" in str(badge.render())

            card_text = " ".join(str(w.render()) for w in card.query(Label))

            # Guarantee 1: 100% local model execution
            assert "100% local model execution" in card_text
            # Guarantee 2: zero document cloud telemetry
            assert "zero document cloud telemetry" in card_text.lower()
            # Guarantee 3: encrypted local SQLCipher storage
            assert "encrypted local sqlcipher storage" in card_text.lower()

    asyncio.run(_test())


def test_wizard_modal_keyboard_navigation_highlights_privacy_card_and_switch(tmp_path):
    """Verify keyboard navigation clearly highlights both the privacy card and AI consent switch."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test() as pilot:
            modal = WizardModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.1)

            card = modal.query_one("#privacy-card", Vertical)
            sw_consent = modal.query_one("#switch-consent", Switch)

            # Focus the privacy card
            card.focus()
            await pilot.pause(0.05)
            assert app.focused == card
            assert modal.focused == card

            # Advance focus using Tab to AI consent switch
            await pilot.press("tab")
            await pilot.pause(0.05)
            assert app.focused == sw_consent
            assert modal.focused == sw_consent

            # Shift-Tab navigates back to privacy card
            await pilot.press("shift+tab")
            await pilot.pause(0.05)
            assert app.focused == card

    asyncio.run(_test())


def test_wizard_modal_screen_reader_announcements_on_focus(tmp_path):
    """Verify screen reader accessibility announcements include privacy disclosure when focusing AI consent switch."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test() as pilot:
            modal = WizardModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.1)

            card = modal.query_one("#privacy-card", Vertical)
            sw_consent = modal.query_one("#switch-consent", Switch)

            # Focus card and check announcement
            card.focus()
            await pilot.pause(0.05)
            messages = [a["message"] for a in modal.announcements]
            assert any(
                "privacy disclosure card focused" in m.lower()
                and "100% on-device & offline" in m.lower()
                for m in messages
            )

            # Focus switch and check announcement contains disclosure text
            sw_consent.focus()
            await pilot.pause(0.05)
            messages = [a["message"] for a in modal.announcements]
            assert any(
                "ai consent switch focused" in m.lower()
                and PRIVACY_GUARANTEE_ANNOUNCEMENT in m
                for m in messages
            )

    asyncio.run(_test())


def test_wizard_modal_screen_reader_announcements_on_toggle(tmp_path):
    """Verify screen reader announces state changes and offline guarantees when toggling AI consent switch."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = False
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test() as pilot:
            modal = WizardModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.1)

            sw_consent = modal.query_one("#switch-consent", Switch)
            log_w = app.query_one("#tui-log", Log)

            # Toggle enabled
            before_enable_ann = len(modal.announcements)
            before_enable_lines = len(log_w.lines)
            sw_consent.value = True
            await pilot.pause(0.05)
            enable_anns = [
                a["message"] for a in modal.announcements[before_enable_ann:]
            ]
            enable_lines = list(log_w.lines[before_enable_lines:])
            assert len(enable_anns) == 1
            assert enable_anns[0] == (
                f"AI consent enabled. {PRIVACY_GUARANTEE_ANNOUNCEMENT}"
            )
            assert len(enable_lines) == 1
            assert enable_anns[0] in enable_lines[0]

            # Toggle disabled
            before_disable_ann = len(modal.announcements)
            before_disable_lines = len(log_w.lines)
            sw_consent.value = False
            await pilot.pause(0.05)
            disable_anns = [
                a["message"] for a in modal.announcements[before_disable_ann:]
            ]
            disable_lines = list(log_w.lines[before_disable_lines:])
            assert len(disable_anns) == 1
            assert disable_anns[0] == (
                f"AI consent disabled. {PRIVACY_GUARANTEE_ANNOUNCEMENT}"
            )
            assert len(disable_lines) == 1
            assert disable_anns[0] in disable_lines[0]

    asyncio.run(_test())


def test_wizard_modal_a11y_compliance(tmp_path):
    """Verify WizardModal passes full WCAG 2.1 accessibility compliance audits without violations."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test() as pilot:
            modal = WizardModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.1)

            # Audit compliance
            audit_res = modal.audit_a11y_compliance()
            assert audit_res["compliant"] is True, (
                f"A11y violations found: {audit_res['violations']}"
            )

            violations = inspect_tui_component(modal)
            assert len(violations) == 0, f"Violations found: {violations}"

    asyncio.run(_test())


def test_wizard_modal_narrow_viewport_responsiveness(tmp_path):
    """Verify WizardModal adapts cleanly to narrow terminal viewports (<80 cols) without crashing or overflowing."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test(size=(60, 30)) as pilot:
            modal = WizardModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.1)

            assert "narrow" in modal.classes
            card = modal.query_one("#privacy-card", Vertical)
            assert card is not None
            badge = card.query_one("#privacy-badge", Label)
            assert "[100% On-Device & Offline]" in str(badge.render())

    asyncio.run(_test())


def test_wizard_modal_reflects_real_local_model_status(tmp_path):
    """AC 1: Clean profile displays missing status instead of verified; verified and downloading states reflect reality."""
    import hashlib

    from app.config import get_app_dir
    from app.core.downloader import _VERIFICATION_CACHE, DownloadManager, DownloadState
    from app.core.shared_registry import SharedModelRegistry

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test() as pilot:
            # 1. Clean profile -> Missing local model weights
            modal = WizardModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.05)
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            status_lbl = modal.query_one("#lbl-wizard-model-status", Label)
            rendered = str(status_lbl.render())
            assert "Missing local model weights" in rendered
            assert "verified." not in rendered.lower()
            app.pop_screen()
            await pilot.pause(0.05)

            # 2. Active download -> Downloading status
            dm = DownloadManager.get_instance()
            dm.transition_to(DownloadState.DOWNLOADING)
            dm.state["progress"] = 0.42
            modal_dl = WizardModal(settings)
            app.push_screen(modal_dl)
            await pilot.pause(0.05)
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)
            rendered_dl = str(
                modal_dl.query_one("#lbl-wizard-model-status", Label).render()
            )
            assert "Downloading local AI model weights (42%)" in rendered_dl
            app.pop_screen()
            dm.reset_instance()
            await pilot.pause(0.05)

            # 3. Verified local bundle -> Verified status
            model_dir = get_app_dir() / "model"
            model_dir.mkdir(parents=True, exist_ok=True)
            bundle_payloads = {
                "model.onnx": b"onnx-bytes",
                "config.json": b'{"model_type": "bert"}',
                "tokenizer.json": b'{"version": "1.0"}',
                "tokenizer_config.json": b'{"do_lower_case": true}',
                "special_tokens_map.json": b'{"cls_token": "[CLS]"}',
                "vocab.txt": b"[PAD]\n[CLS]\n",
                "version.txt": b"1.0.0",
            }
            expected_hashes = {}
            for fname, payload in bundle_payloads.items():
                (model_dir / fname).write_bytes(payload)
                expected_hashes[fname] = hashlib.sha256(payload).hexdigest()
            SharedModelRegistry.get_instance().register_expected_hashes(
                "model_download", expected_hashes
            )
            _VERIFICATION_CACHE.clear()

            # 3a. Verified local bundle WITHOUT onnxruntime (with consent on) -> [AI: Fallback] guidance
            from unittest.mock import patch

            settings.AI_CONSENT_GRANTED = True
            with patch(
                "app.core.downloader.is_onnxruntime_available", return_value=False
            ):
                modal_no_onnx = WizardModal(settings)
                app.push_screen(modal_no_onnx)
                await pilot.pause(0.05)
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)
                rendered_no_onnx = str(
                    modal_no_onnx.query_one("#lbl-wizard-model-status", Label).render()
                )
                assert "[AI: Fallback]" in rendered_no_onnx
                assert "smart-autosorter[ml]" in rendered_no_onnx
                app.pop_screen()
                await pilot.pause(0.05)

            # 3b. Verified local bundle WITH onnxruntime (with consent on) -> [AI: Active]
            with patch(
                "app.core.downloader.is_onnxruntime_available", return_value=True
            ):
                modal_ok = WizardModal(settings)
                app.push_screen(modal_ok)
                await pilot.pause(0.05)
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)
                rendered_ok = str(
                    modal_ok.query_one("#lbl-wizard-model-status", Label).render()
                )
                assert "Verified local AI model weights ready on disk." in rendered_ok

                # 3c. Unchecking consent with verified local weights warns about scrub/purge on Finish
                modal_ok.query_one("#switch-consent", Switch).value = False
                await pilot.pause(0.05)
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)
                rendered_disabled = str(
                    modal_ok.query_one("#lbl-wizard-model-status", Label).render()
                )
                assert "[AI: Disabled]" in rendered_disabled
                assert "scrub" in rendered_disabled.lower()
                assert "purge" in rendered_disabled.lower()

    asyncio.run(_test())


def test_wizard_finish_with_consent_provisions_or_falls_back_cleanly(tmp_path):
    """AC 2 & AC 3: Finishing onboarding with consent starts background download, scans immediately, and updates status badge."""
    import hashlib
    import shutil
    from unittest.mock import patch

    from textual.widgets import Button, Checkbox, Input, Static

    from app.config import get_app_dir
    from app.core.downloader import _VERIFICATION_CACHE, DownloadManager, DownloadState
    from app.core.shared_registry import SharedModelRegistry

    async def _test():
        workspace = tmp_path / "onboarding_ws"
        workspace.mkdir()
        (workspace / "invoice_2025.txt").write_text("Quarterly tax invoice $450.00")

        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        async with app.run_test() as pilot:
            modal = WizardModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.05)

            modal.query_one("#input-dir", Input).value = str(workspace)
            modal.query_one("#switch-consent", Switch).value = True
            modal.query_one(
                "#input-wizard-proxy", Input
            ).value = "http://proxy.corp.local:8080"
            await pilot.pause(0.05)

            dm = DownloadManager.get_instance()

            def _fake_start_download(
                url, target_dir, progress_callback=None, proxy=None, settings=None
            ):
                dm.transition_to(DownloadState.DOWNLOADING)
                dm.state["progress"] = 0.35

            with (
                patch(
                    "app.core.downloader.is_onnxruntime_available",
                    return_value=True,
                ),
                patch.object(
                    dm, "start_download", side_effect=_fake_start_download
                ) as mock_dl,
                patch.object(app, "action_scan_directory") as mock_scan,
            ):
                modal.query_one("#btn-finish", Button).press()
                await pilot.pause(0.1)

                assert settings.AI_CONSENT_GRANTED is True
                assert settings.PROXY == "http://proxy.corp.local:8080"
                mock_dl.assert_called_once()
                assert (
                    mock_dl.call_args.kwargs["proxy"] == "http://proxy.corp.local:8080"
                )
                assert mock_dl.call_args.kwargs["settings"] is settings
                mock_scan.assert_called_once()

            sb = app.query_one("#status-bar", Static)
            assert "[AI: Downloading 35%]" in str(sb.render())

            # Simulate offline / failed download -> switches to [AI: Fallback]
            dm.transition_to(DownloadState.FAILED)
            dm.state["error"] = "Offline network error"
            app._poll_ai_provisioning_status()
            await pilot.pause(0.05)
            assert "[AI: Fallback]" in str(sb.render())

            # Simulate background download finishing with verified weights -> switches to [AI: Active]
            model_dir = get_app_dir() / "model"
            model_dir.mkdir(parents=True, exist_ok=True)
            bundle_payloads = {
                "model.onnx": b"onnx-bytes",
                "config.json": b'{"model_type": "bert"}',
                "tokenizer.json": b'{"version": "1.0"}',
                "tokenizer_config.json": b'{"do_lower_case": true}',
                "special_tokens_map.json": b'{"cls_token": "[CLS]"}',
                "vocab.txt": b"[PAD]\n[CLS]\n",
                "version.txt": b"1.0.0",
            }
            expected_hashes = {}
            for fname, payload in bundle_payloads.items():
                (model_dir / fname).write_bytes(payload)
                expected_hashes[fname] = hashlib.sha256(payload).hexdigest()
            SharedModelRegistry.get_instance().register_expected_hashes(
                "model_download", expected_hashes
            )
            _VERIFICATION_CACHE.clear()
            dm.transition_to(DownloadState.DOWNLOADING)
            dm.transition_to(DownloadState.COMPLETED)
            dm.state["error"] = None

            # Without onnxruntime -> stays [AI: Fallback] even with verified weights
            with patch(
                "app.core.downloader.is_onnxruntime_available", return_value=False
            ):
                app._last_ai_poll_token = None
                app._poll_ai_provisioning_status()
                await pilot.pause(0.05)
                assert "[AI: Fallback]" in str(sb.render())

            # With onnxruntime available -> switches to [AI: Active]
            dm.transition_to(DownloadState.DOWNLOADING)
            dm.transition_to(DownloadState.COMPLETED)
            with patch(
                "app.core.downloader.is_onnxruntime_available", return_value=True
            ):
                app._last_ai_poll_token = None
                app._poll_ai_provisioning_status()
                await pilot.pause(0.05)
                assert "[AI: Active]" in str(sb.render())

            # Verify deferring download skips start_download and displays [AI: Fallback]
            shutil.rmtree(model_dir, ignore_errors=True)
            _VERIFICATION_CACHE.clear()
            dm.reset_instance()
            dm2 = DownloadManager.get_instance()

            modal2 = WizardModal(settings)
            app.push_screen(modal2)
            await pilot.pause(0.05)
            modal2.query_one("#switch-consent", Switch).value = True
            modal2.query_one("#chk-defer-download", Checkbox).value = True
            with patch.object(dm2, "start_download") as mock_dl2:
                modal2.query_one("#btn-finish", Button).press()
                await pilot.pause(0.1)
                mock_dl2.assert_not_called()
            assert "[AI: Fallback]" in str(sb.render())

    asyncio.run(_test())


def test_wizard_demo_preset_auto_enables_sample_corpus_and_renders_non_empty_plan(
    tmp_path, monkeypatch
):
    """AC 4: Choosing Demo Workspace enables sample generation automatically and produces a non-empty plan."""
    import os

    from textual.widgets import Button, Checkbox, Input, Tree

    from app.core.rule_templates import (
        BUILTIN_STARTER_TEMPLATES,
        get_recommended_starter_pack_ids,
    )
    from app.demo import get_demo_workspace_dir

    app_dir = tmp_path / "app_state"
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.chdir(tmp_path)

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test() as pilot:
            modal = WizardModal(settings)
            app.push_screen(modal)
            await settle_tui(app, pilot)

            chk_sample = modal.query_one("#chk-sample-corpus", Checkbox)
            assert chk_sample.value is False

            # Choose Demo Workspace preset
            modal.query_one("#preset-demo", Button).press()
            await settle_tui(app, pilot)

            assert chk_sample.value is True
            demo_dir = modal.query_one("#input-dir", Input).value
            assert demo_dir == str(get_demo_workspace_dir())
            assert not (tmp_path / "sandbox" / "demo_workspace").exists()

            # All 10 built-in starter packs should be selected and active (not staged disabled)
            demo_packs = get_recommended_starter_pack_ids("demo")
            assert len(demo_packs) == len(BUILTIN_STARTER_TEMPLATES) == 10
            for pack_id in demo_packs:
                assert (
                    modal.query_one(f"#chk-template-{pack_id}", Checkbox).value is True
                )
            assert (
                modal.query_one("#chk-wizard-stage-disabled", Checkbox).value is False
            )

            # Finish setup and wait for workspace scan to populate non-empty plan tree
            modal.query_one("#btn-finish", Button).press()
            for _ in range(150):
                await pilot.pause(0.1)
                if app.plan:
                    break

            assert os.path.exists(os.path.join(demo_dir, "demo_finance.txt"))
            assert len(app.plan) > 0
            tree = app.query_one("#plan-tree", Tree)
            node_labels = [str(child.label) for child in tree.root.children]
            assert not any("Empty Workspace" in lbl for lbl in node_labels)

            # Verify 29 active keyword rules and 16 active policies scoped to demo folder; globals untouched
            scoped_demo = settings.for_folder(demo_dir, fallback_to_global=False)
            assert len(scoped_demo.KEYWORD_RULES) == 29
            assert len(scoped_demo.POLICIES) == 16
            assert all(
                p.get("enabled", True) is not False for p in scoped_demo.POLICIES
            )
            assert settings.KEYWORD_RULES == {}
            assert settings.POLICIES == []

    asyncio.run(_test())


def test_wizard_80x24_unchecked_starter_packs_live_rule_counter_and_finish_toast(
    tmp_path,
):
    """AC 1 & AC 2: Opening WizardModal in 80x24 leaves starter packs unchecked, renders pinned rule counter, and emits Finish toast."""
    from unittest.mock import patch

    from textual.widgets import Button, Checkbox, Label

    from app.core.rule_templates import (
        BUILTIN_STARTER_TEMPLATES,
        get_starter_template_by_id,
    )

    async def _test():
        workspace = tmp_path / "compact_ws"
        workspace.mkdir()
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = None
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        async with app.run_test(size=(80, 24)) as pilot:
            modal = WizardModal(settings, current_dir=str(workspace))
            app.push_screen(modal)
            await pilot.pause(0.1)

            assert modal.has_class("compact")
            for pack in BUILTIN_STARTER_TEMPLATES:
                assert (
                    modal.query_one(f"#chk-template-{pack.id}", Checkbox).value is False
                )

            counter = modal.query_one("#lbl-wizard-rule-summary", Label)
            finish_btn = modal.query_one("#btn-finish", Button)
            assert "Selected: 0 keyword rules, 0 policies" in str(counter.render())
            # Pinned counter sits inside .button-row directly above #btn-finish and within 80x24 viewport
            assert counter.region.y < finish_btn.region.y
            assert finish_btn.region.bottom <= 24

            # Check two starter packs -> live counter updates immediately
            modal.query_one("#chk-template-financial_tax", Checkbox).value = True
            modal.query_one("#chk-template-personal_admin", Checkbox).value = True
            await pilot.pause(0.05)

            fin_pack = get_starter_template_by_id("financial_tax")
            adm_pack = get_starter_template_by_id("personal_admin")
            assert fin_pack is not None and adm_pack is not None
            expected_kw = len(set(fin_pack.keyword_rules) | set(adm_pack.keyword_rules))
            expected_pol = len(fin_pack.policies) + len(adm_pack.policies)

            updated_counter = str(counter.render())
            assert (
                f"Selected: {expected_kw} keyword rules, {expected_pol} policies (2 packs)"
                in updated_counter
            )

            with (
                patch.object(app, "notify") as mock_notify,
                patch.object(app, "action_scan_directory"),
            ):
                finish_btn.press()
                await settle_tui(app, pilot)

                mock_notify.assert_called_once()
                toast_msg = str(mock_notify.call_args.args[0])
                assert f"{expected_kw} keyword rule(s)" in toast_msg
                assert f"{expected_pol} policy rule(s)" in toast_msg

    asyncio.run(_test())


def test_wizard_downloads_and_documents_presets_stage_recommended_packs(
    tmp_path, monkeypatch
):
    """Downloads and Documents presets stage recommended packs disabled, expand starter packs, preserve manual toggles, and save disabled rules on Finish."""
    from unittest.mock import patch

    from textual.widgets import Button, Checkbox, Collapsible, Input, Label

    from app.core.rule_templates import get_recommended_starter_pack_ids

    fake_home = tmp_path / "home"
    fake_downloads = fake_home / "Downloads"
    fake_documents = fake_home / "Documents"
    fake_downloads.mkdir(parents=True)
    fake_documents.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test(size=(100, 30)) as pilot:
            modal = WizardModal(settings, current_dir=str(tmp_path))
            app.push_screen(modal)
            await pilot.pause(0.05)

            # Secondary sections start collapsed while essential controls are mounted
            starter_col = modal.query_one(
                "#wizard-starter-packs-collapsible", Collapsible
            )
            adv_col = modal.query_one(
                "#wizard-advanced-options-collapsible", Collapsible
            )
            assert starter_col.collapsed is True
            assert adv_col.collapsed is True
            assert (
                modal.query_one("#chk-wizard-stage-disabled", Checkbox).value is False
            )

            # Press Downloads preset -> 3 Downloads packs staged disabled and section expanded
            modal.query_one("#preset-downloads", Button).press()
            await pilot.pause(0.05)

            dl_packs = get_recommended_starter_pack_ids("downloads")
            assert len(dl_packs) == 3
            for pack_id in dl_packs:
                assert (
                    modal.query_one(f"#chk-template-{pack_id}", Checkbox).value is True
                )
            assert starter_col.collapsed is False
            assert modal.query_one("#chk-wizard-stage-disabled", Checkbox).value is True

            summary_lbl = modal.query_one("#lbl-wizard-rule-summary", Label)
            summary_text = str(summary_lbl.render())
            assert "[staged disabled]" in summary_text
            assert "-> Ebooks" in summary_text

            # Manually toggle a non-preset pack and switch to Documents -> clears Downloads packs, selects 6 Documents packs, preserves manual pack & staged state
            modal.query_one("#chk-template-developer_workspace", Checkbox).value = True
            await pilot.pause(0.05)
            modal.query_one("#preset-documents", Button).press()
            await pilot.pause(0.05)

            for pack_id in dl_packs:
                assert (
                    modal.query_one(f"#chk-template-{pack_id}", Checkbox).value is False
                )
            doc_packs = get_recommended_starter_pack_ids("documents")
            assert len(doc_packs) == 6
            for pack_id in doc_packs:
                assert (
                    modal.query_one(f"#chk-template-{pack_id}", Checkbox).value is True
                )
            assert (
                modal.query_one("#chk-template-developer_workspace", Checkbox).value
                is True
            )
            assert starter_col.collapsed is False
            assert modal.query_one("#chk-wizard-stage-disabled", Checkbox).value is True

            doc_summary = str(
                modal.query_one("#lbl-wizard-rule-summary", Label).render()
            )
            assert "[staged disabled]" in doc_summary
            assert "(7 packs)" in doc_summary

            # Finish saves Documents packs into disabled rule stores
            modal.query_one("#input-dir", Input).value = str(fake_documents)
            await pilot.pause(0.05)
            with patch.object(app, "action_scan_directory") as mock_scan:
                modal.query_one("#btn-finish", Button).press()
                await settle_tui(app, pilot)
                mock_scan.assert_called_once()

            scoped_docs = settings.for_folder(str(fake_documents))
            assert "invoice" in scoped_docs.DISABLED_KEYWORD_RULES
            assert "contract" in scoped_docs.DISABLED_KEYWORD_RULES
            assert "resume" in scoped_docs.DISABLED_KEYWORD_RULES
            assert "invoice" not in scoped_docs.KEYWORD_RULES
            assert len(scoped_docs.POLICIES) > 0
            assert all(p.get("enabled") is False for p in scoped_docs.POLICIES)

            # Open wizard again, pick Downloads preset, and Finish -> saves Downloads packs into disabled rule stores
            modal2 = WizardModal(settings, current_dir=str(fake_downloads))
            app.push_screen(modal2)
            await pilot.pause(0.05)
            modal2.query_one("#preset-downloads", Button).press()
            await pilot.pause(0.05)
            assert (
                modal2.query_one(
                    "#wizard-starter-packs-collapsible", Collapsible
                ).collapsed
                is False
            )
            assert (
                modal2.query_one("#chk-wizard-stage-disabled", Checkbox).value is True
            )
            modal2.query_one("#input-dir", Input).value = str(fake_downloads)
            await pilot.pause(0.05)
            with patch.object(app, "action_scan_directory") as mock_scan2:
                modal2.query_one("#btn-finish", Button).press()
                await settle_tui(app, pilot)
                mock_scan2.assert_called_once()

            scoped_dl = settings.for_folder(str(fake_downloads))
            assert "ebook" in scoped_dl.DISABLED_KEYWORD_RULES
            assert "screen_recording" in scoped_dl.DISABLED_KEYWORD_RULES
            assert "ebook" not in scoped_dl.KEYWORD_RULES
            assert len(scoped_dl.POLICIES) > 0
            assert all(p.get("enabled") is False for p in scoped_dl.POLICIES)

    asyncio.run(_test())


def test_wizard_preset_respects_manual_stage_disabled_uncheck_and_wraps_summary(
    tmp_path, monkeypatch
):
    """Unchecking #chk-wizard-stage-disabled persists across preset switches and saves active rules on Finish."""
    from unittest.mock import patch

    from textual.widgets import Button, Checkbox, Collapsible, Input, Label

    fake_home = tmp_path / "home"
    fake_downloads = fake_home / "Downloads"
    fake_documents = fake_home / "Documents"
    fake_downloads.mkdir(parents=True)
    fake_documents.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test(size=(80, 30)) as pilot:
            modal = WizardModal(settings, current_dir=str(tmp_path))
            app.push_screen(modal)
            await pilot.pause(0.05)

            # Pressing Downloads enables staging, expands collapsible, and wraps long summary text
            modal.query_one("#preset-downloads", Button).press()
            await pilot.pause(0.05)

            chk_stage = modal.query_one("#chk-wizard-stage-disabled", Checkbox)
            starter_col = modal.query_one(
                "#wizard-starter-packs-collapsible", Collapsible
            )
            summary_lbl = modal.query_one("#lbl-wizard-rule-summary", Label)

            assert chk_stage.value is True
            assert starter_col.collapsed is False
            assert "[staged disabled]" in str(summary_lbl.render())
            # Summary wraps instead of truncating to 1 line at narrow width
            assert summary_lbl.region.height >= 2

            # User explicitly unchecks staging -> switching presets must not re-enable staging
            chk_stage.value = False
            await pilot.pause(0.05)
            modal.query_one("#preset-documents", Button).press()
            await pilot.pause(0.05)

            assert chk_stage.value is False
            assert "[active]" in str(summary_lbl.render())

            modal.query_one("#input-dir", Input).value = str(fake_documents)
            await pilot.pause(0.05)
            with patch.object(app, "action_scan_directory") as mock_scan:
                modal.query_one("#btn-finish", Button).press()
                await settle_tui(app, pilot)
                mock_scan.assert_called_once()

            scoped_docs = settings.for_folder(str(fake_documents))
            assert "invoice" in scoped_docs.KEYWORD_RULES
            assert "invoice" not in scoped_docs.DISABLED_KEYWORD_RULES
            assert len(scoped_docs.POLICIES) > 0
            assert all(p.get("enabled", True) is True for p in scoped_docs.POLICIES)

    asyncio.run(_test())


def test_wizard_collapsed_sections_expand_and_save_advanced_choices(tmp_path):
    """Expanding collapsed sections allows staging rules disabled, toggling packs, setting proxy, and enabling quarantine."""
    from unittest.mock import patch

    from textual.widgets import Button, Checkbox, Collapsible, Input, Label, Switch

    async def _test():
        ws = tmp_path / "adv_ws"
        ws.mkdir()
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)

        async with app.run_test(size=(100, 35)) as pilot:
            modal = WizardModal(settings, current_dir=str(ws))
            app.push_screen(modal)
            await pilot.pause(0.05)

            starter_col = modal.query_one(
                "#wizard-starter-packs-collapsible", Collapsible
            )
            adv_col = modal.query_one(
                "#wizard-advanced-options-collapsible", Collapsible
            )
            assert starter_col.collapsed is True
            assert adv_col.collapsed is True

            # Expand both sections
            starter_col.collapsed = False
            adv_col.collapsed = False
            await pilot.pause(0.05)
            assert starter_col.collapsed is False
            assert adv_col.collapsed is False

            # Configure starter staging + pack + proxy + quarantine switches
            modal.query_one("#chk-wizard-stage-disabled", Checkbox).value = True
            modal.query_one("#chk-template-financial_tax", Checkbox).value = True
            modal.query_one(
                "#input-wizard-proxy", Input
            ).value = "http://proxy.internal:3128"
            modal.query_one("#switch-wizard-quarantine-critical", Switch).value = True
            modal.query_one("#switch-wizard-quarantine-high", Switch).value = True
            await pilot.pause(0.05)

            summary = str(modal.query_one("#lbl-wizard-rule-summary", Label).render())
            assert "[staged disabled]" in summary

            with patch.object(app, "action_scan_directory") as mock_scan:
                modal.query_one("#btn-finish", Button).press()
                await settle_tui(app, pilot)
                mock_scan.assert_called_once()

            assert settings.PROXY == "http://proxy.internal:3128"
            assert settings.AUTO_QUARANTINE_RATINGS == ["CRITICAL", "HIGH"]
            scoped = settings.for_folder(str(ws))
            assert "invoice" in scoped.DISABLED_KEYWORD_RULES
            assert "invoice" not in scoped.KEYWORD_RULES
            assert len(scoped.POLICIES) > 0
            assert all(p.get("enabled") is False for p in scoped.POLICIES)

    asyncio.run(_test())


def test_wizard_playground_sync_works_while_starter_packs_collapsed(tmp_path):
    """Bidirectional sync with SamplePlaygroundModal updates starter packs and summary while collapsed."""
    from textual.widgets import Button, Checkbox, Collapsible, Label

    from app.ui.modals.sample_playground import SamplePlaygroundModal

    async def _test():
        ws = tmp_path / "pg_sync_ws"
        ws.mkdir()
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)

        async with app.run_test(size=(100, 30)) as pilot:
            modal = WizardModal(settings, current_dir=str(ws))
            app.push_screen(modal)
            await pilot.pause(0.05)

            starter_col = modal.query_one(
                "#wizard-starter-packs-collapsible", Collapsible
            )
            assert starter_col.collapsed is True

            modal.query_one("#btn-open-playground", Button).press()
            for _ in range(60):
                await pilot.pause(0.05)
                if isinstance(app.screen, SamplePlaygroundModal) and app.screen.query(
                    "#chk-playground-stage-disabled"
                ):
                    break
            assert isinstance(app.screen, SamplePlaygroundModal)

            pg = app.screen
            pg.query_one("#chk-playground-pack-legal_contracts", Checkbox).value = True
            pg.query_one("#chk-playground-stage-disabled", Checkbox).value = False
            await pilot.pause(0.05)
            await pilot.press("escape")
            await pilot.pause(0.1)

            assert isinstance(app.screen, WizardModal)
            assert starter_col.collapsed is True
            assert (
                modal.query_one("#chk-template-legal_contracts", Checkbox).value is True
            )
            assert (
                modal.query_one("#chk-wizard-stage-disabled", Checkbox).value is False
            )
            summary = str(modal.query_one("#lbl-wizard-rule-summary", Label).render())
            assert "[active]" in summary

    asyncio.run(_test())


def test_wizard_proxy_input_is_masked(tmp_path):
    """Verify #input-wizard-proxy renders with password=True while preserving decrypted .value on save."""
    from unittest.mock import patch

    from textual.widgets import Button, Input, Switch

    async def _test():
        ws = tmp_path / "masked_proxy_ws"
        ws.mkdir()
        raw_proxy = "http://alice:proxy-pass@proxy.example.com:8080"
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.PROXY = raw_proxy
        app = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)

        async with app.run_test(size=(100, 30)) as pilot:
            modal = WizardModal(settings, current_dir=str(ws))
            app.push_screen(modal)
            await pilot.pause(0.05)

            inp_proxy = modal.query_one("#input-wizard-proxy", Input)
            assert inp_proxy.password is True
            assert inp_proxy.value == raw_proxy

            modal.query_one("#input-dir", Input).value = str(ws)
            modal.query_one("#switch-consent", Switch).value = False
            await pilot.pause(0.05)

            with patch.object(app, "action_scan_directory"):
                modal.query_one("#btn-finish", Button).press()
                await pilot.pause(0.1)

            assert settings.PROXY == raw_proxy

    asyncio.run(_test())


def test_wizard_open_playground_preserves_explicit_packs_and_staging_state(tmp_path):
    """Explicit wizard pack choices and staging state are preserved when opening SamplePlaygroundModal."""
    from textual.widgets import Button, Checkbox

    from app.ui.modals.sample_playground import SamplePlaygroundModal

    async def _test():
        ws = tmp_path / "explicit_packs_ws"
        ws.mkdir()
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)

        async with app.run_test(size=(100, 30)) as pilot:
            modal = WizardModal(settings, current_dir=str(ws))
            app.push_screen(modal)
            await pilot.pause(0.05)

            modal.query_one("#chk-template-medical_health", Checkbox).value = True
            modal.query_one("#chk-wizard-stage-disabled", Checkbox).value = True
            await pilot.pause(0.05)

            modal.query_one("#btn-open-playground", Button).press()
            for _ in range(60):
                await pilot.pause(0.05)
                if isinstance(app.screen, SamplePlaygroundModal) and app.screen.query(
                    "#chk-playground-stage-disabled"
                ):
                    break

            assert isinstance(app.screen, SamplePlaygroundModal)
            pg = app.screen
            assert pg._get_selected_pack_ids() == ["medical_health"]
            assert (
                pg.query_one("#chk-playground-stage-disabled", Checkbox).value is True
            )

    asyncio.run(_test())


def test_wizard_modal_import_external_rules_button_and_summary_refresh(tmp_path):
    """Verify WizardModal exposes Import External Rules button, opens RuleImportModal, and refreshes summary."""
    from textual.widgets import Button, Input

    from app.ui.modals.rules import RuleImportModal

    yaml_path = tmp_path / "onboarding_organize.yaml"
    yaml_path.write_text(
        """
rules:
  - name: "Move statements"
    filters:
      - name: statement
    actions:
      - move: Finance/Statements
""",
        encoding="utf-8",
    )

    async def _test():
        ws = tmp_path / "wizard_import_ws"
        ws.mkdir()
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)

        async with app.run_test(size=(100, 34)) as pilot:
            modal = WizardModal(settings, current_dir=str(ws))
            app.push_screen(modal)
            await pilot.pause(0.1)

            btn_import = modal.query_one("#btn-import-rules", Button)
            assert "Import External Rules" in str(btn_import.label)

            # 1. Open RuleImportModal and cancel cleanly back to WizardModal
            modal.action_import_rules()
            await pilot.pause(0.1)
            assert isinstance(app.screen, RuleImportModal)
            app.screen.action_cancel()
            await pilot.pause(0.1)
            assert isinstance(app.screen, WizardModal)

            # 2. Open RuleImportModal, parse & merge organize YAML, verify summary refresh
            modal.action_import_rules()
            await pilot.pause(0.1)
            assert isinstance(app.screen, RuleImportModal)
            import_modal = app.screen
            import_modal.query_one("#input-rule-file-path", Input).value = str(
                yaml_path
            )
            import_modal.action_parse_file()
            await pilot.pause(0.1)
            import_modal.action_merge_rules()
            await pilot.pause(0.1)

            assert isinstance(app.screen, WizardModal)
            summary_text = str(
                modal.query_one("#lbl-wizard-rule-summary", Label).render()
            )
            assert "+1 imported rule" in summary_text
            assert (
                settings.DISABLED_KEYWORD_RULES.get("statement") == "Finance/Statements"
            )

    asyncio.run(_test())


def test_wizard_proxy_reveal_toggle_switches_masking_and_label(tmp_path):
    """Verify #btn-wizard-toggle-proxy toggles #input-wizard-proxy password masking and button label."""
    from textual.widgets import Button, Collapsible, Input

    async def _test():
        ws = tmp_path / "toggle_proxy_ws"
        ws.mkdir()
        raw_proxy = "http://alice:proxy-pass@proxy.example.com:8080"
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.PROXY = raw_proxy
        app = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)

        async with app.run_test(size=(100, 30)) as pilot:
            modal = WizardModal(settings, current_dir=str(ws))
            app.push_screen(modal)
            await pilot.pause(0.05)

            adv = modal.query_one("#wizard-advanced-options-collapsible", Collapsible)
            adv.collapsed = False
            await pilot.pause(0.05)

            inp_proxy = modal.query_one("#input-wizard-proxy", Input)
            btn_toggle = modal.query_one("#btn-wizard-toggle-proxy", Button)
            assert inp_proxy.password is True
            assert str(btn_toggle.label) == "Show"

            btn_toggle.press()
            await pilot.pause(0.05)
            assert inp_proxy.password is False
            assert str(btn_toggle.label) == "Hide"
            assert inp_proxy.value == raw_proxy

            btn_toggle.press()
            await pilot.pause(0.05)
            assert inp_proxy.password is True
            assert str(btn_toggle.label) == "Show"

    asyncio.run(_test())


def test_wizard_rejects_malformed_proxy_inline_without_echoing_credentials(tmp_path):
    """Verify malformed proxy URLs block Finish, expand Advanced Setup, focus proxy input, and hide credentials."""
    from unittest.mock import patch

    from textual.widgets import Button, Collapsible, Input, Label, Static, Switch

    async def _test():
        ws = tmp_path / "bad_proxy_ws"
        ws.mkdir()
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.PROXY = "http://good.proxy.local:8080"
        app = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)

        async with app.run_test(size=(100, 30)) as pilot:
            modal = WizardModal(settings, current_dir=str(ws))
            app.push_screen(modal)
            await pilot.pause(0.05)

            bad_proxy = "ftp://bob:topsecretpw@proxy.example.com:8080"
            modal.query_one("#input-dir", Input).value = str(ws)
            modal.query_one("#switch-consent", Switch).value = False
            modal.query_one("#input-wizard-proxy", Input).value = bad_proxy
            await pilot.pause(0.05)

            with patch.object(app, "action_scan_directory") as mock_scan:
                modal.query_one("#btn-finish", Button).press()
                await pilot.pause(0.1)

            assert isinstance(app.screen, WizardModal)
            mock_scan.assert_not_called()
            assert settings.PROXY == "http://good.proxy.local:8080"

            adv = modal.query_one("#wizard-advanced-options-collapsible", Collapsible)
            assert adv.collapsed is False

            proxy_err = str(modal.query_one("#lbl-wizard-proxy-error", Label).render())
            banner_err = str(modal.query_one("#lbl-error", Static).render())
            assert "HTTP or HTTPS" in proxy_err
            assert "HTTP or HTTPS" in banner_err
            assert "bob" not in proxy_err
            assert "topsecretpw" not in proxy_err
            assert "bob" not in banner_err
            assert "topsecretpw" not in banner_err
            assert app.focused is modal.query_one("#input-wizard-proxy", Input)

            # Editing the proxy input clears both inline and general error banners
            modal.query_one(
                "#input-wizard-proxy", Input
            ).value = "http://fixed.proxy.local:3128"
            await pilot.pause(0.05)
            assert str(modal.query_one("#lbl-wizard-proxy-error", Label).render()) == ""
            assert str(modal.query_one("#lbl-error", Static).render()) == ""

    asyncio.run(_test())


def test_wizard_decryption_failed_proxy_expands_warns_and_blocks_finish(tmp_path):
    """Verify <DECRYPTION_FAILED> proxy expands Advanced Setup on open and blocks Finish until cleared/replaced."""
    from unittest.mock import patch

    from textual.widgets import Button, Collapsible, Input, Label, Switch

    async def _test():
        ws = tmp_path / "decrypt_fail_proxy_ws"
        ws.mkdir()
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.PROXY = "<DECRYPTION_FAILED>"
        app = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)

        async with app.run_test(size=(100, 30)) as pilot:
            modal = WizardModal(settings, current_dir=str(ws))
            app.push_screen(modal)
            await pilot.pause(0.05)

            adv = modal.query_one("#wizard-advanced-options-collapsible", Collapsible)
            assert adv.collapsed is False
            initial_err = str(
                modal.query_one("#lbl-wizard-proxy-error", Label).render()
            )
            assert "failed decryption" in initial_err.lower()

            modal.query_one("#input-dir", Input).value = str(ws)
            modal.query_one("#switch-consent", Switch).value = False
            await pilot.pause(0.05)

            with patch.object(app, "action_scan_directory") as mock_scan:
                modal.query_one("#btn-finish", Button).press()
                await pilot.pause(0.1)

            assert isinstance(app.screen, WizardModal)
            mock_scan.assert_not_called()
            assert app.focused is modal.query_one("#input-wizard-proxy", Input)
            assert settings.PROXY == "<DECRYPTION_FAILED>"

            # Clearing the broken proxy allows Finish to succeed
            modal.query_one("#input-wizard-proxy", Input).value = ""
            await pilot.pause(0.05)
            with patch.object(app, "action_scan_directory") as mock_scan2:
                modal.query_one("#btn-finish", Button).press()
                await settle_tui(app, pilot)

            assert not isinstance(app.screen, WizardModal)
            mock_scan2.assert_called_once()
            assert settings.PROXY == ""

    asyncio.run(_test())


def test_wizard_finish_verifies_download_opener_after_update_proxy(tmp_path):
    """Verify WizardModal.action_finish calls dm.get_opener() after dm.update_proxy and surfaces NetworkError."""
    from unittest.mock import MagicMock, patch

    from textual.widgets import Button, Input, Switch

    from app.core.downloader import NetworkError

    async def _test():
        ws = tmp_path / "opener_check_ws"
        ws.mkdir()
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)

        fake_dm = MagicMock()
        fake_dm.state = {"is_downloading": False}
        fake_dm.get_opener.side_effect = NetworkError(
            "Invalid proxy configuration: simulated opener failure"
        )

        async with app.run_test(size=(100, 30)) as pilot:
            modal = WizardModal(settings, current_dir=str(ws))
            app.push_screen(modal)
            await pilot.pause(0.05)

            modal.query_one("#input-dir", Input).value = str(ws)
            modal.query_one("#switch-consent", Switch).value = True
            modal.query_one(
                "#input-wizard-proxy", Input
            ).value = "http://proxy.example.com:8080"
            await pilot.pause(0.05)

            with (
                patch(
                    "app.core.downloader.is_onnxruntime_available", return_value=True
                ),
                patch(
                    "app.core.downloader.DownloadManager.get_instance",
                    return_value=fake_dm,
                ),
                patch("app.ui.notifications.notify") as mock_notify,
                patch.object(app, "action_scan_directory"),
            ):
                modal.query_one("#btn-finish", Button).press()
                await pilot.pause(0.1)

            fake_dm.update_proxy.assert_called_once_with(
                "http://proxy.example.com:8080"
            )
            fake_dm.get_opener.assert_called_once_with()
            fake_dm.start_download.assert_not_called()
            assert any(
                call.kwargs.get("type") == "warning"
                and "simulated opener failure" in str(call.args[0])
                for call in mock_notify.call_args_list
            )

    asyncio.run(_test())
