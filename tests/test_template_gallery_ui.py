"""TUI integration tests for onboarding starter template gallery and settings integration."""

import asyncio
from unittest.mock import patch

import pytest
from textual.widgets import Button, Checkbox

from smart_autosorter.config import AppSettings
from smart_autosorter.core.rule_templates import apply_starter_templates
from smart_autosorter.ui.modals.wizard import PRIVACY_GUARANTEE_ANNOUNCEMENT
from smart_autosorter.ui.tui import (
    AutoSorterTUI,
    SettingsModal,
    TemplateGalleryModal,
    WizardModal,
)

pytestmark = pytest.mark.xdist_group(name="tui_modals_rules")


async def _wait_for_mounted_screen(pilot, screen_cls, *, max_pauses: int = 10):
    """Drain pilot cycles until ``screen_cls`` is active and fully mounted."""
    for _ in range(max_pauses):
        await pilot.pause()
        screen = pilot.app.screen
        if isinstance(screen, screen_cls) and screen.is_mounted:
            await pilot.pause()
            return screen
    return pilot.app.screen


def test_wizard_modal_starter_templates_applied(tmp_path):
    """Verify clean wizard onboarding leaves starter packs unchecked, and checking packs populates settings."""
    from textual.widgets import Checkbox

    from smart_autosorter.core.rule_templates import BUILTIN_STARTER_TEMPLATES

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = None
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

        async with app.run_test() as pilot:
            modal = await _wait_for_mounted_screen(pilot, WizardModal)
            assert isinstance(modal, WizardModal)
            assert modal.is_mounted

            # Clean profile: all starter packs default to unchecked
            for pack in BUILTIN_STARTER_TEMPLATES:
                chk = modal.query_one(f"#chk-template-{pack.id}", Checkbox)
                assert chk.value is False

            # Finishing with none checked adds zero hidden rules
            modal.action_finish()
            await pilot.pause()

            scoped = settings.for_folder(app.base_dir)
            assert scoped.KEYWORD_RULES == {}
            assert scoped.POLICIES == []

            # Re-open wizard, opt into starter templates (default applies active rules immediately), and finish
            modal2 = WizardModal(settings, current_dir=app.base_dir)
            await app.push_screen(modal2)
            await pilot.pause()
            assert (
                modal2.query_one("#chk-wizard-stage-disabled", Checkbox).value is False
            )
            modal2.query_one("#chk-template-financial_tax", Checkbox).value = True
            modal2.query_one("#chk-template-personal_admin", Checkbox).value = True
            modal2.action_finish()
            await pilot.pause()

            scoped_after = settings.for_folder(app.base_dir)
            assert "invoice" in scoped_after.KEYWORD_RULES
            assert "utility" in scoped_after.KEYWORD_RULES
            assert len(scoped_after.POLICIES) > 0
            assert all(p.get("enabled", True) is True for p in scoped_after.POLICIES)

            # Opting into disabled staging writes rules disabled for review
            modal3 = WizardModal(settings, current_dir=app.base_dir)
            await app.push_screen(modal3)
            await pilot.pause()
            modal3.query_one("#chk-wizard-stage-disabled", Checkbox).value = True
            modal3.query_one("#chk-template-office_hr", Checkbox).value = True
            modal3.action_finish()
            await pilot.pause()

            scoped_staged = settings.for_folder(app.base_dir)
            assert "resume" in scoped_staged.DISABLED_KEYWORD_RULES
            assert any(p.get("enabled") is False for p in scoped_staged.POLICIES)

    asyncio.run(_test())


def test_template_gallery_modal_apply_packs(tmp_path):
    """Verify post-onboarding template pack selection from TemplateGalleryModal populates settings."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            gallery_modal = TemplateGalleryModal(settings)
            app.push_screen(gallery_modal)
            await pilot.pause(0.1)

            assert isinstance(app.screen, TemplateGalleryModal)

            # Check legal contracts and medical health template checkboxes
            gallery_modal.query_one("#chk-gallery-legal_contracts").value = True
            gallery_modal.query_one("#chk-gallery-medical_health").value = True

            # Default stages rules disabled into FOLDER_RULE_SCOPES[app.base_dir]
            gallery_modal.action_apply_templates()
            await pilot.pause(0.1)

            scoped = settings.for_folder(app.base_dir)
            assert "contract" in scoped.DISABLED_KEYWORD_RULES
            assert "prescription" in scoped.DISABLED_KEYWORD_RULES
            assert any(
                "insurance claim" in p.get("expression", "")
                and p.get("enabled") is False
                for p in scoped.POLICIES
            )

            # Unchecking stage-disabled activates selected packs immediately
            gallery_active = TemplateGalleryModal(settings)
            app.push_screen(gallery_active)
            await pilot.pause(0.1)
            gallery_active.query_one(
                "#chk-gallery-stage-disabled", Checkbox
            ).value = False
            gallery_active.query_one(
                "#chk-gallery-developer_workspace", Checkbox
            ).value = True
            gallery_active.action_apply_templates()
            await pilot.pause(0.1)

            scoped_active = settings.for_folder(app.base_dir)
            assert "changelog" in scoped_active.KEYWORD_RULES

    asyncio.run(_test())


def test_settings_modal_launches_template_gallery(tmp_path):
    """Verify SettingsModal provides access to TemplateGalleryModal via button action."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            settings_modal = SettingsModal(settings)
            app.push_screen(settings_modal)
            await pilot.pause(0.1)

            assert isinstance(app.screen, SettingsModal)

            # Trigger open template gallery button action
            settings_modal.action_open_templates()
            await pilot.pause(0.1)

            # Verify TemplateGalleryModal is displayed
            assert isinstance(app.screen, TemplateGalleryModal)

    asyncio.run(_test())


def test_wizard_modal_switch_and_checkbox_announcements(tmp_path):
    """Verify toggling switches and checkboxes in WizardModal emits screen reader announcements."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = False
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            modal = WizardModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.1)
            assert isinstance(app.screen, WizardModal)

            from textual.widgets import Checkbox, Switch

            # Toggle AI Consent switch
            sw_consent = modal.query_one("#switch-consent", Switch)
            sw_consent.value = True
            await pilot.pause(0.05)
            sw_consent.value = False
            await pilot.pause(0.05)

            # Toggle Sample Corpus checkbox
            chk_sample = modal.query_one("#chk-sample-corpus", Checkbox)
            chk_sample.value = True
            await pilot.pause(0.05)
            chk_sample.value = False
            await pilot.pause(0.05)

            # Toggle Template Checkbox
            chk_med = modal.query_one("#chk-template-medical_health", Checkbox)
            chk_med.value = True
            await pilot.pause(0.05)
            chk_med.value = False
            await pilot.pause(0.05)

            messages = [a["message"] for a in modal.announcements]
            assert f"AI consent enabled. {PRIVACY_GUARANTEE_ANNOUNCEMENT}" in messages
            assert f"AI consent disabled. {PRIVACY_GUARANTEE_ANNOUNCEMENT}" in messages
            assert "Sample document corpus generation enabled." in messages
            assert "Sample document corpus generation disabled." in messages
            assert "Medical & Health Records template pack selected." in messages
            assert "Medical & Health Records template pack deselected." in messages

    asyncio.run(_test())


def test_template_gallery_modal_checkbox_announcements(tmp_path):
    """Verify toggling checkboxes in TemplateGalleryModal emits screen reader announcements."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            gallery_modal = TemplateGalleryModal(settings)
            app.push_screen(gallery_modal)
            await pilot.pause(0.1)

            assert isinstance(app.screen, TemplateGalleryModal)

            from textual.widgets import Checkbox

            chk_legal = gallery_modal.query_one(
                "#chk-gallery-legal_contracts", Checkbox
            )
            chk_legal.value = True
            await pilot.pause(0.05)
            chk_legal.value = False
            await pilot.pause(0.05)

            messages = [a["message"] for a in gallery_modal.announcements]
            assert "Legal & Contracts template pack selected." in messages
            assert "Legal & Contracts template pack deselected." in messages

    asyncio.run(_test())


def test_modal_rapid_back_to_back_toggles_emit_synchronous_deduplicated_announcements(
    tmp_path,
):
    """Rapid toggles emit announcements synchronously and deduplicate async Changed bubbling."""

    async def _test():
        from textual.widgets import Checkbox, Switch

        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            gallery_modal = TemplateGalleryModal(settings)
            app.push_screen(gallery_modal)
            await pilot.pause(0.1)

            chk_legal = gallery_modal.query_one(
                "#chk-gallery-legal_contracts", Checkbox
            )
            chk_legal.value = True
            chk_legal.value = False

            immediate_messages = [a["message"] for a in gallery_modal.announcements]
            assert (
                immediate_messages.count("Legal & Contracts template pack selected.")
                == 1
            )
            assert (
                immediate_messages.count("Legal & Contracts template pack deselected.")
                == 1
            )

            await pilot.pause(0.1)
            drained_messages = [a["message"] for a in gallery_modal.announcements]
            assert (
                drained_messages.count("Legal & Contracts template pack selected.") == 1
            )
            assert (
                drained_messages.count("Legal & Contracts template pack deselected.")
                == 1
            )

            gallery_modal.dismiss()
            await pilot.pause(0.1)

            wizard_modal = WizardModal(settings)
            app.push_screen(wizard_modal)
            await pilot.pause(0.1)

            sw_consent = wizard_modal.query_one("#switch-consent", Switch)
            sw_consent.value = False
            sw_consent.value = True

            wizard_immediate = [a["message"] for a in wizard_modal.announcements]
            expected_disabled = f"AI consent disabled. {PRIVACY_GUARANTEE_ANNOUNCEMENT}"
            expected_enabled = f"AI consent enabled. {PRIVACY_GUARANTEE_ANNOUNCEMENT}"
            assert wizard_immediate.count(expected_disabled) == 1
            assert wizard_immediate.count(expected_enabled) == 1

            await pilot.pause(0.1)
            wizard_drained = [a["message"] for a in wizard_modal.announcements]
            assert wizard_drained.count(expected_disabled) == 1
            assert wizard_drained.count(expected_enabled) == 1

    asyncio.run(_test())


def test_modal_unrecognized_controls_handled_gracefully(tmp_path):
    """Verify unrecognized switch or checkbox IDs do not emit empty announcements or crash."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = False
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            modal = WizardModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.1)
            assert isinstance(app.screen, WizardModal)

            from textual.widgets import Checkbox, Switch

            dummy_sw = Switch(id="switch-unknown")
            sw_event = Switch.Changed(dummy_sw, True)
            modal.on_switch_changed(sw_event)

            dummy_chk = Checkbox(id="chk-unknown")
            chk_event = Checkbox.Changed(dummy_chk, True)
            modal.on_checkbox_changed(chk_event)

            messages = [a["message"] for a in modal.announcements]
            assert not any("unknown" in m for m in messages)
            assert not any(m == "" for m in messages)

    asyncio.run(_test())


def test_apply_starter_templates_propagates_save_error(tmp_path):
    """Verify apply_starter_templates propagates save errors when settings._save raises an exception."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    with patch.object(AppSettings, "_trigger_save"):
        with patch.object(
            AppSettings, "_save", side_effect=OSError("Disk write error")
        ):
            with pytest.raises(OSError, match="Disk write error"):
                apply_starter_templates(settings, ["legal_contracts"])


def test_template_gallery_modal_rescan_on_success(tmp_path):
    """Verify template gallery triggers action_scan_directory on successful template application."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            gallery_modal = TemplateGalleryModal(settings)
            app.push_screen(gallery_modal)
            await pilot.pause(0.1)

            with patch.object(app, "action_scan_directory") as mock_scan:
                gallery_modal.query_one("#chk-gallery-legal_contracts").value = True
                gallery_modal.action_apply_templates()
                await pilot.pause(0.1)

                mock_scan.assert_called_once()

    asyncio.run(_test())


def test_template_gallery_modal_error_notification_on_save_failure(tmp_path):
    """Verify template gallery notifies with severity='error' when template application save fails."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            gallery_modal = TemplateGalleryModal(settings)
            app.push_screen(gallery_modal)
            await pilot.pause(0.1)

            gallery_modal.query_one("#chk-gallery-legal_contracts").value = True

            with patch.object(AppSettings, "_trigger_save"):
                with patch.object(
                    AppSettings, "_save", side_effect=OSError("Permission denied")
                ):
                    with patch.object(app, "notify") as mock_notify:
                        gallery_modal.action_apply_templates()
                        await pilot.pause(0.1)

                        mock_notify.assert_called_once()
                        assert mock_notify.call_args[1].get("severity") == "error"
                        assert (
                            "Failed to apply starter rule template pack(s)"
                            in mock_notify.call_args[0][0]
                        )

            messages = [a["message"] for a in gallery_modal.announcements]
            assert any(
                "Failed to apply starter rule template pack(s)" in m for m in messages
            )

    asyncio.run(_test())


def test_wizard_modal_save_error_handled(tmp_path):
    """Verify WizardModal handles save errors when applying template packs without crashing."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = False
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            modal = WizardModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.1)

            modal.query_one("#chk-template-legal_contracts").value = True

            with patch.object(AppSettings, "_trigger_save"):
                with patch.object(
                    AppSettings, "_save", side_effect=OSError("Disk full")
                ):
                    with patch.object(app, "notify") as mock_notify:
                        modal.action_finish()
                        await pilot.pause(0.1)

                        mock_notify.assert_called()
                        error_notifications = [
                            call
                            for call in mock_notify.call_args_list
                            if call[1].get("severity") == "error"
                        ]
                        assert len(error_notifications) > 0

    asyncio.run(_test())


def test_template_gallery_modal_dismissal(tmp_path, mocker):
    """Verify TemplateGalleryModal dismisses via close button and escape key."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

        # Test action_cancel delegates to action_close
        modal = TemplateGalleryModal(settings)
        close_spy = mocker.spy(modal, "action_close")
        dismiss_mock = mocker.patch.object(modal, "dismiss")
        announce_mock = mocker.patch.object(modal, "announce")

        modal.action_cancel()
        close_spy.assert_called_once()
        dismiss_mock.assert_called_once_with(None)
        announce_mock.assert_called_once_with("Closed starter rule template gallery.")

        async with app.run_test() as pilot:
            await pilot.pause(0.1)

            # Close button
            gallery1 = TemplateGalleryModal(settings)
            app.push_screen(gallery1)
            await pilot.pause(0.1)
            assert isinstance(app.screen, TemplateGalleryModal)

            gallery1.query_one("#btn-close-gallery", Button).press()
            await pilot.pause(0.1)
            assert not isinstance(app.screen, TemplateGalleryModal)

            # Escape key
            gallery2 = TemplateGalleryModal(settings)
            app.push_screen(gallery2)
            await pilot.pause(0.1)
            assert isinstance(app.screen, TemplateGalleryModal)

            await pilot.press("escape")
            await pilot.pause(0.1)
            assert not isinstance(app.screen, TemplateGalleryModal)

    asyncio.run(_test())


def test_template_gallery_modal_split_preview_and_scoped_badges(tmp_path):
    """Opening TemplateGalleryModal with app.base_dir shows patterns, target folders, notes, and Active/Staged badges without resetting installed state."""
    from textual.widgets import Checkbox, DataTable, Label

    async def _test():
        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True

        scoped = settings.for_folder(str(downloads))
        # Seed `media_downloads` as Active and `screenshots_captures` as Staged
        apply_starter_templates(scoped, ["media_downloads"], stage_disabled=False)
        apply_starter_templates(scoped, ["screenshots_captures"], stage_disabled=True)

        app = AutoSorterTUI(
            settings=settings, base_dir=str(downloads), skip_wizard=True
        )
        async with app.run_test(size=(110, 32)) as pilot:
            await pilot.pause(0.1)
            gallery = TemplateGalleryModal(settings)
            app.push_screen(gallery)
            await pilot.pause(0.1)

            # Verify installed badges reflect scoped state and checkboxes stay unchecked so reopening doesn't reset state
            badge_media = str(
                gallery.query_one("#lbl-gallery-status-media_downloads", Label).render()
            )
            badge_shots = str(
                gallery.query_one(
                    "#lbl-gallery-status-screenshots_captures", Label
                ).render()
            )
            assert "[Active]" in badge_media
            assert "[Staged]" in badge_shots
            assert (
                gallery.query_one("#chk-gallery-media_downloads", Checkbox).value
                is False
            )
            assert (
                gallery.query_one("#chk-gallery-screenshots_captures", Checkbox).value
                is False
            )

            # Verify split-pane DataTable renders patterns, target folders, notes, and status for focused pack
            table = gallery.query_one("#dt-template-preview", DataTable)
            assert table.row_count > 0
            rows = [
                tuple(str(cell) for cell in table.get_row_at(i))
                for i in range(table.row_count)
            ]
            # Each row is (Pattern, Kind, Target Folder, Note, Status)
            assert any(
                r[0] == "ebook"
                and r[2] == "Ebooks"
                and len(r[3]) > 0
                and "Active" in r[4]
                for r in rows
            )

            # Closing without checking anything preserves installed Active and Staged state intact
            gallery.query_one("#btn-close-gallery", Button).press()
            await pilot.pause(0.1)
            scoped_after = settings.for_folder(str(downloads))
            assert "ebook" in scoped_after.KEYWORD_RULES
            assert "screen_recording" in scoped_after.DISABLED_KEYWORD_RULES

    asyncio.run(_test())
