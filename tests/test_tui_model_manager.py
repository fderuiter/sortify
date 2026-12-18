"""Tests for dedicated interactive ModelManagerModal in Textual TUI."""

import asyncio
import os
import shutil
import tempfile
from unittest.mock import patch

import pytest
from textual.widgets import Input, Label, ProgressBar

from app.config import AppSettings
from app.core.downloader import DownloadManager
from app.ui.tui import (
    AutoSorterTUI,
    ModelManagerModal,
    SettingsModal,
    inspect_tui_component,
)

pytestmark = pytest.mark.xdist_group(name="tui_onboarding_models")


@pytest.fixture
def temp_workspace():
    tmp = tempfile.mkdtemp()
    yield tmp
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture(autouse=True)
def reset_dm():
    DownloadManager.reset_instance()
    yield
    DownloadManager.reset_instance()


def test_model_manager_modal_accessibility_audit():
    """Verify ModelManagerModal passes WCAG 2.1 accessibility inspection."""
    settings = AppSettings()
    modal = ModelManagerModal(settings=settings)
    violations = inspect_tui_component(modal)
    assert len(violations) == 0, f"Accessibility violations found: {violations}"


def test_model_manager_open_via_hotkey(temp_workspace):
    """Verify Ctrl+M hotkey opens ModelManagerModal."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            title = modal.query_one("#modal-title")
            title_text = str(title.render())
            assert title_text == "Interactive Model Management"
            assert "[" not in title_text and "]" not in title_text

            # Close via Escape
            await pilot.press("escape")
            await pilot.pause(0.1)
            assert not isinstance(app.screen, ModelManagerModal)

    asyncio.run(_test())


def test_model_manager_open_via_settings_button(temp_workspace):
    """Verify clicking Model Manager button in SettingsModal opens ModelManagerModal."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            app.action_open_settings()
            await pilot.pause(0.1)

            settings_modal = app.screen
            assert isinstance(settings_modal, SettingsModal)

            settings_modal.action_open_model_manager()
            await pilot.pause(0.1)

            assert isinstance(app.screen, ModelManagerModal)

    asyncio.run(_test())


def test_model_manager_display_status_missing(temp_workspace):
    """Verify status labels when model file is missing."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            lbl_status = modal.query_one("#lbl-model-status", Label)
            assert "Missing" in str(lbl_status.content) or "Not Downloaded" in str(
                lbl_status.content
            )

    asyncio.run(_test())


def test_model_manager_start_download_and_progress(temp_workspace):
    """Verify starting download updates progress bar, throughput label, and screen reader announcements."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            dm = DownloadManager.get_instance()
            dm.state["is_downloading"] = True
            dm.state["progress"] = 0.45
            dm.state["status_text"] = "Downloaded 15.00MB of 33.33MB (45.0%)"

            modal._poll_download_status()
            await pilot.pause(0.1)

            pb = modal.query_one("#progress-bar", ProgressBar)
            assert pb.progress == pytest.approx(45.0)

            lbl_prog = modal.query_one("#lbl-progress-status", Label)
            assert "Downloaded 15.00MB" in str(lbl_prog.content)

            # Finish download
            dm.state["is_downloading"] = False
            dm.state["progress"] = 1.0
            dm.state["success"] = True
            dm.state["status_text"] = "Download complete!"

            modal._poll_download_status()
            await pilot.pause(0.1)

            assert (
                modal.get_last_announcement()
                == "Model download completed successfully."
            )

    asyncio.run(_test())


def test_model_manager_cancelled_download_never_announces_success(temp_workspace):
    """Verify that cancelled downloads never announce success even if success flag is set."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            dm = DownloadManager.get_instance()
            dm.state["is_downloading"] = True
            modal._poll_download_status()
            await pilot.pause(0.1)

            # Cancel the download
            dm.cancel_download()

            # Stale / race condition sets success flag
            dm.state["success"] = True

            modal._poll_download_status()
            await pilot.pause(0.1)

            # Announcement must be cancelled, NEVER success
            assert modal.get_last_announcement() == "Model download cancelled."
            assert (
                modal.get_last_announcement()
                != "Model download completed successfully."
            )

            lbl_prog = modal.query_one("#lbl-progress-status", Label)
            assert "cancelled" in str(lbl_prog.content).lower()

    asyncio.run(_test())


def test_model_manager_cancel_download(temp_workspace):
    """Verify clicking Cancel button stops background download."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            dm = DownloadManager.get_instance()
            dm.state["is_downloading"] = True
            modal._refresh_ui_state()

            modal.action_cancel_download()
            await pilot.pause(0.1)

            assert dm.state["is_downloading"] is False
            assert modal.get_last_announcement() == "Cancelled model download."

    asyncio.run(_test())


def test_model_manager_retry_download(temp_workspace):
    """Verify clicking Retry Download restarts model download process."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            with (
                patch(
                    "app.core.downloader.is_onnxruntime_available", return_value=True
                ),
                patch.object(DownloadManager, "start_download") as mock_start,
            ):
                modal.action_retry_download()
                await pilot.pause(0.1)

                mock_start.assert_called_once()
                assert modal.get_last_announcement() == "Retrying model download."

    asyncio.run(_test())


def test_model_manager_delete_model(temp_workspace):
    """Verify clicking Delete Model invokes delete_model_async thread-safely."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            model_dir = modal._resolve_model_dir()
            os.makedirs(model_dir, exist_ok=True)
            with open(os.path.join(model_dir, "model.onnx"), "wb") as f:
                f.write(b"dummy_weights")
            modal._refresh_ui_state()

            with patch.object(DownloadManager, "delete_model_async") as mock_delete:
                modal.action_delete_model()
                await pilot.pause(0.1)

                mock_delete.assert_called_once()
                assert "Deleting model weights" in modal.get_last_announcement()

    asyncio.run(_test())


def test_model_manager_proxy_setting_sync(temp_workspace):
    """Verify proxy input syncs with AppSettings and DownloadManager dynamically."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            inp_proxy = modal.query_one("#input-proxy", Input)
            inp_proxy.value = "http://127.0.0.1:8080"

            with (
                patch(
                    "app.core.downloader.is_onnxruntime_available", return_value=True
                ),
                patch.object(DownloadManager, "start_download"),
            ):
                modal.action_start_download()
                await pilot.pause(0.1)

                assert settings.PROXY == "http://127.0.0.1:8080"
                assert DownloadManager.get_instance()._proxy == "http://127.0.0.1:8080"

    asyncio.run(_test())


def test_model_manager_responsive_layout_narrow(temp_workspace):
    """Verify ModelManagerModal applies narrow class on narrow viewports (<80 width)."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test(size=(70, 24)) as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, ModelManagerModal)
            assert "narrow" in modal.classes

    asyncio.run(_test())


def test_model_manager_verification_status_requires_complete_tokenizer_bundle(
    temp_workspace, monkeypatch
):
    """Removing vocab.txt or tokenizer_config.json changes verification label to an incomplete warning instead of Valid."""
    import hashlib

    from app.core.shared_registry import SharedModelRegistry

    app_dir = os.path.join(temp_workspace, "autosorter_app")
    monkeypatch.setenv("AUTOSORTER_APP_DIR", app_dir)

    bundle_payloads = {
        "model.onnx": b"onnx-weights-bytes",
        "config.json": b'{"model_type": "bert", "hidden_size": 384}',
        "tokenizer.json": b'{"version": "1.0"}',
        "tokenizer_config.json": b'{"do_lower_case": true}',
        "special_tokens_map.json": b'{"cls_token": "[CLS]"}',
        "vocab.txt": b"[PAD]\n[UNK]\n[CLS]\n[SEP]\n",
        "version.txt": b"1.0.0",
    }
    expected_hashes = {
        fname: hashlib.sha256(content).hexdigest()
        for fname, content in bundle_payloads.items()
    }
    SharedModelRegistry.get_instance().register_expected_hashes(
        "model_download", expected_hashes
    )

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test(size=(80, 24)) as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            modal = app.screen
            assert isinstance(modal, ModelManagerModal)
            model_dir = modal._resolve_model_dir()
            os.makedirs(model_dir, exist_ok=True)
            for fname, content in bundle_payloads.items():
                with open(os.path.join(model_dir, fname), "wb") as f:
                    f.write(content)

            modal._refresh_ui_state()
            await pilot.pause(0.05)
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            lbl_hash = modal.query_one("#lbl-model-hash", Label)
            assert "Valid" in str(lbl_hash.content)

            # Remove vocab.txt -> Incomplete warning instead of Valid
            os.remove(os.path.join(model_dir, "vocab.txt"))
            modal._refresh_ui_state()
            await pilot.pause(0.05)
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)
            hash_text_no_vocab = str(lbl_hash.content)
            assert "Valid" not in hash_text_no_vocab
            assert "Incomplete" in hash_text_no_vocab
            assert "vocab.txt" in hash_text_no_vocab

            # Restore vocab.txt and remove tokenizer_config.json -> Incomplete warning instead of Valid
            with open(os.path.join(model_dir, "vocab.txt"), "wb") as f:
                f.write(bundle_payloads["vocab.txt"])
            os.remove(os.path.join(model_dir, "tokenizer_config.json"))
            modal._refresh_ui_state()
            await pilot.pause(0.05)
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)
            hash_text_no_tok_cfg = str(lbl_hash.content)
            assert "Valid" not in hash_text_no_tok_cfg
            assert "Incomplete" in hash_text_no_tok_cfg
            assert "tokenizer_config.json" in hash_text_no_tok_cfg

    asyncio.run(_test())


def test_model_manager_ml_guidance_and_80x24_button_containment(
    temp_workspace, monkeypatch
):
    """Verify ModelManagerModal shows ml install hint when onnxruntime is absent and wraps all 5 buttons inside the modal border on 80x24 terminals."""
    from textual.widgets import Button

    app_dir = os.path.join(temp_workspace, "autosorter_app")
    monkeypatch.setenv("AUTOSORTER_APP_DIR", app_dir)

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        with patch.dict("sys.modules", {"onnxruntime": None}):
            async with app.run_test(size=(80, 24)) as pilot:
                app.action_open_model_manager()
                await pilot.pause(0.1)
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)

                modal = app.screen
                assert isinstance(modal, ModelManagerModal)

                lbl_guidance = modal.query_one("#lbl-ml-guidance", Label)
                assert lbl_guidance.display is True
                rendered_guidance = str(lbl_guidance.render())
                assert "smart-autosorter[ml]" in rendered_guidance
                assert "TF-IDF" in rendered_guidance

                modal_box = modal.query_one(".modal-box")
                box_region = modal_box.region
                assert box_region.width <= 80
                assert box_region.height <= 24

                for btn_id in (
                    "#btn-start",
                    "#btn-cancel-dl",
                    "#btn-retry",
                    "#btn-delete",
                    "#btn-save-settings",
                    "#btn-close",
                ):
                    btn = modal.query_one(btn_id)
                    btn_region = btn.region
                    assert btn_region.width > 0 and btn_region.height > 0
                    assert btn_region.x >= box_region.x, (
                        f"{btn_id} left {btn_region.x} outside modal {box_region.x}"
                    )
                    assert btn_region.right <= box_region.right, (
                        f"{btn_id} right {btn_region.right} overflows modal {box_region.right}"
                    )
                    assert btn_region.y >= box_region.y, (
                        f"{btn_id} top {btn_region.y} outside modal {box_region.y}"
                    )
                    assert btn_region.bottom <= box_region.bottom, (
                        f"{btn_id} bottom {btn_region.bottom} overflows modal {box_region.bottom}"
                    )
                assert (
                    str(modal.query_one("#btn-cancel-dl", Button).label)
                    == "Stop Download"
                )

                # Populate verified weights without onnxruntime -> literal ([AI: Fallback]) suffix renders intact
                import hashlib

                from app.core.downloader import _VERIFICATION_CACHE
                from app.core.shared_registry import SharedModelRegistry

                model_dir = os.path.join(app_dir, "model")
                os.makedirs(model_dir, exist_ok=True)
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
                    with open(os.path.join(model_dir, fname), "wb") as fh:
                        fh.write(payload)
                    expected_hashes[fname] = hashlib.sha256(payload).hexdigest()
                SharedModelRegistry.get_instance().register_expected_hashes(
                    "model_download", expected_hashes
                )
                _VERIFICATION_CACHE.clear()
                modal._refresh_ui_state()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)

                rendered_status = str(
                    modal.query_one("#lbl-model-status", Label).render()
                )
                assert (
                    "Status: Downloaded & Present ([AI: Fallback])" in rendered_status
                )

    asyncio.run(_test())


def test_model_manager_proxy_input_is_masked(temp_workspace):
    """Verify #input-proxy renders with password=True while preserving decrypted .value on save."""

    async def _test():
        raw_proxy = "http://alice:proxy-pass@proxy.example.com:8080"
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        settings._settings_model.PROXY = raw_proxy
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            inp_proxy = modal.query_one("#input-proxy", Input)
            assert inp_proxy.password is True
            assert inp_proxy.value == raw_proxy

            with (
                patch(
                    "app.core.downloader.is_onnxruntime_available", return_value=True
                ),
                patch.object(DownloadManager, "start_download"),
            ):
                modal.action_start_download()
                await pilot.pause(0.1)

                assert settings.PROXY == raw_proxy
                assert DownloadManager.get_instance()._proxy == raw_proxy

    asyncio.run(_test())


def test_model_manager_save_provisioning_persists_all_fields_without_download(
    tmp_path,
) -> None:
    """Saving provisioning settings persists all five fields without downloading and reloads them on reopen."""
    from textual.widgets import Button, Select

    from app.core.security_advisory import SecurityAdvisoryClient

    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    mirror_url = "https://models.corp.internal/Xenova/all-MiniLM-L6-v2/resolve/main/onnx/model.onnx"
    advisory_url = "https://models.corp.internal/api/advisories"
    proxy_url = "http://alice:proxy-pass@proxy.corp.internal:8080"

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )
        dismissed_results: list[object] = []

        async with app.run_test(size=(80, 24)) as pilot:
            modal = ModelManagerModal(settings=settings)
            app.push_screen(modal, dismissed_results.append)
            await pilot.pause(0.1)

            btn_save = modal.query_one("#btn-save-settings", Button)
            assert btn_save.display is True

            modal.query_one("#input-model-url", Input).value = mirror_url
            modal.query_one(
                "#input-trusted-hosts", Input
            ).value = "models.corp.internal, artifacts.corp.internal"
            modal.query_one("#input-advisory-endpoint", Input).value = advisory_url
            modal.query_one("#select-advisory-policy", Select).value = "permissive"
            modal.query_one("#input-proxy", Input).value = proxy_url

            with patch.object(DownloadManager, "start_download") as mock_start:
                modal.action_save_all_settings()
                await pilot.pause(0.05)

                mock_start.assert_not_called()
                status_lbl = modal.query_one("#lbl-provisioning-status", Label)
                assert status_lbl.display is True
                assert "saved" in str(status_lbl.content).lower()

            assert settings.MODEL_URL == mirror_url
            assert settings.TRUSTED_MODEL_HOSTS == [
                "models.corp.internal",
                "artifacts.corp.internal",
            ]
            assert settings.SECURITY_ADVISORY_ENDPOINT == advisory_url
            assert settings.SECURITY_ADVISORY_FALLBACK_POLICY == "permissive"
            assert settings.PROXY == proxy_url
            assert DownloadManager.get_instance()._proxy == proxy_url
            assert SecurityAdvisoryClient.get_instance()._settings is settings

            modal.action_close()
            await pilot.pause(0.05)
            assert len(dismissed_results) == 1
            result = dismissed_results[0]
            assert isinstance(result, dict)
            assert result["changed"] is True
            assert set(result["fields"]) == {
                "MODEL_URL",
                "TRUSTED_MODEL_HOSTS",
                "SECURITY_ADVISORY_ENDPOINT",
                "SECURITY_ADVISORY_FALLBACK_POLICY",
                "PROXY",
            }

        # Reopen after restart with reloaded AppSettings
        reloaded = AppSettings(filepath=settings_path)
        assert reloaded.MODEL_URL == mirror_url
        assert reloaded.TRUSTED_MODEL_HOSTS == [
            "models.corp.internal",
            "artifacts.corp.internal",
        ]
        assert reloaded.SECURITY_ADVISORY_ENDPOINT == advisory_url
        assert reloaded.SECURITY_ADVISORY_FALLBACK_POLICY == "permissive"
        assert reloaded.PROXY == proxy_url

        app2 = AutoSorterTUI(
            settings=reloaded, base_dir=str(workspace), skip_wizard=True
        )
        async with app2.run_test(size=(100, 34)) as pilot:
            app2.action_open_model_manager()
            await pilot.pause(0.1)
            reopened = app2.screen
            assert isinstance(reopened, ModelManagerModal)
            assert reopened.query_one("#input-model-url", Input).value == mirror_url
            assert (
                reopened.query_one("#input-trusted-hosts", Input).value
                == "models.corp.internal, artifacts.corp.internal"
            )
            assert (
                reopened.query_one("#input-advisory-endpoint", Input).value
                == advisory_url
            )
            assert (
                reopened.query_one("#select-advisory-policy", Select).value
                == "permissive"
            )
            assert reopened.query_one("#input-proxy", Input).value == proxy_url

    asyncio.run(_test())


def test_model_manager_provisioning_enter_submission_saves_without_download(
    tmp_path,
) -> None:
    """Pressing Enter on a provisioning input triggers save without starting a download."""
    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    mirror_url = "https://models.corp.internal/model.onnx"

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        async with app.run_test(size=(100, 34)) as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)
            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            modal.query_one(
                "#input-trusted-hosts", Input
            ).value = "models.corp.internal"
            inp_url = modal.query_one("#input-model-url", Input)
            inp_url.value = mirror_url
            inp_url.focus()
            await pilot.pause(0.05)

            with patch.object(DownloadManager, "start_download") as mock_start:
                await pilot.press("enter")
                await pilot.pause(0.1)
                mock_start.assert_not_called()

            assert settings.MODEL_URL == mirror_url
            assert AppSettings(filepath=settings_path).MODEL_URL == mirror_url

    asyncio.run(_test())


def test_model_manager_provisioning_validation_rejects_invalid_and_redacts_proxy(
    tmp_path,
) -> None:
    """Invalid mirror URLs, hosts, advisory endpoints, or proxies fail inline with no partial writes or credential leaks."""
    from app.core.downloader import DEFAULT_MODEL_URL
    from app.core.security_advisory import DEFAULT_ADVISORY_ENDPOINT

    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        settings._save()
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )
        notifications: list[tuple[str, str]] = []

        async with app.run_test(size=(100, 34)) as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)
            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            modal.query_one("#input-trusted-hosts", Input).value = "127.0.0.1"
            modal.query_one(
                "#input-model-url", Input
            ).value = "http://untrusted.example.com/model.onnx"
            modal.query_one(
                "#input-advisory-endpoint", Input
            ).value = "https://untrusted.example.com/api/advisories"
            modal.query_one(
                "#input-proxy", Input
            ).value = "ftp://alice:proxy-pass@proxy.example.com:8080"

            with patch(
                "app.ui.notifications.notify",
                side_effect=lambda msg, type="info", **_kw: notifications.append(
                    (msg, type)
                ),
            ):
                modal.action_save_all_settings()
                await pilot.pause(0.05)

            assert modal.query_one("#lbl-trusted-hosts-validation", Label).display
            assert modal.query_one("#lbl-model-url-validation", Label).display
            assert modal.query_one("#lbl-advisory-endpoint-validation", Label).display
            assert modal.query_one("#lbl-proxy-validation", Label).display
            assert modal.query_one("#lbl-provisioning-status", Label).display

            # Never leak proxy credentials in inline labels, toasts, or announcements
            combined_ui_text = " ".join(
                [
                    str(modal.query_one("#lbl-proxy-validation", Label).content),
                    str(modal.query_one("#lbl-provisioning-status", Label).content),
                    modal.get_last_announcement(),
                    *(msg for msg, _ in notifications),
                ]
            )
            assert "proxy-pass" not in combined_ui_text
            assert any(t == "error" for _, t in notifications)

            # No partial updates written to memory or disk
            assert settings.MODEL_URL == DEFAULT_MODEL_URL
            assert settings.TRUSTED_MODEL_HOSTS == []
            assert settings.SECURITY_ADVISORY_ENDPOINT == DEFAULT_ADVISORY_ENDPOINT
            assert settings.PROXY == ""

            reloaded = AppSettings(filepath=settings_path)
            assert reloaded.MODEL_URL == DEFAULT_MODEL_URL
            assert reloaded.TRUSTED_MODEL_HOSTS == []
            assert reloaded.SECURITY_ADVISORY_ENDPOINT == DEFAULT_ADVISORY_ENDPOINT
            assert reloaded.PROXY == ""

    asyncio.run(_test())


def test_model_manager_provisioning_save_oserror_reports_failure(tmp_path) -> None:
    """Simulating OSError in settings._save() keeps modal open and surfaces inline, toast, and SR errors."""
    from app.core.downloader import DEFAULT_MODEL_URL

    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )
        notifications: list[tuple[str, str]] = []

        async with app.run_test(size=(100, 34)) as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)
            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            modal.query_one(
                "#input-trusted-hosts", Input
            ).value = "models.corp.internal"
            modal.query_one(
                "#input-model-url", Input
            ).value = "https://models.corp.internal/model.onnx"

            with (
                patch.object(
                    AppSettings, "_save", side_effect=OSError("Read-only file system")
                ),
                patch(
                    "app.ui.notifications.notify",
                    side_effect=lambda msg, type="info", **_kw: notifications.append(
                        (msg, type)
                    ),
                ),
            ):
                modal.action_save_all_settings()
                await pilot.pause(0.05)

            assert isinstance(app.screen, ModelManagerModal)
            status_lbl = modal.query_one("#lbl-provisioning-status", Label)
            assert status_lbl.display is True
            assert "read-only file system" in str(status_lbl.content).lower()
            assert any(
                t == "error" and "read-only file system" in m.lower()
                for m, t in notifications
            )
            assert "read-only file system" in modal.get_last_announcement().lower()
            assert settings.MODEL_URL == DEFAULT_MODEL_URL
            assert settings.TRUSTED_MODEL_HOSTS == []

    asyncio.run(_test())


def test_model_manager_whisper_status_plain_language_labels(tmp_path) -> None:
    """#lbl-whisper-status maps all Whisper runtime status codes to plain English without raw enums."""
    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    cases = [
        (
            {
                "ready": True,
                "status": "READY",
                "detail": "Ready (whisper CLI and ffmpeg available).",
            },
            "Ready (whisper + ffmpeg)",
        ),
        (
            {
                "ready": False,
                "status": "MISSING_WHISPER_AND_FFMPEG",
                "detail": "Whisper CLI and FFmpeg not found.",
            },
            "Whisper and FFmpeg missing",
        ),
        (
            {
                "ready": False,
                "status": "MISSING_WHISPER",
                "detail": "Whisper CLI not found.",
            },
            "Whisper CLI missing",
        ),
        (
            {
                "ready": False,
                "status": "MISSING_FFMPEG",
                "detail": "FFmpeg binary not found.",
            },
            "FFmpeg missing",
        ),
        (
            {
                "ready": False,
                "status": "UNKNOWN_INTERNAL_STATE",
                "detail": "Unknown state.",
            },
            "Unavailable",
        ),
    ]

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        async with app.run_test(size=(100, 34)) as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)
            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            for state_payload, expected_label in cases:
                with patch(
                    "app.core.model_registry.inspect_whisper_runtime_state",
                    return_value=state_payload,
                ):
                    modal._refresh_ui_state(force=True)
                    await app.workers.wait_for_complete()
                    await pilot.pause(0.05)

                rendered = str(modal.query_one("#lbl-whisper-status", Label).render())
                assert expected_label in rendered
                raw_status = str(state_payload["status"])
                assert raw_status not in rendered

    asyncio.run(_test())


def test_model_manager_progress_only_ticks_skip_full_ui_refresh(temp_workspace):
    """Progress-only download ticks update progress widgets without calling _refresh_ui_state or _refresh_app_status."""
    from app.core.downloader import DownloadState

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )

        async with app.run_test() as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)
            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            dm = DownloadManager.get_instance()
            with (
                patch.object(
                    modal, "_refresh_ui_state", wraps=modal._refresh_ui_state
                ) as mock_refresh_ui,
                patch.object(
                    modal, "_refresh_app_status", wraps=modal._refresh_app_status
                ) as mock_refresh_app,
            ):
                # Lifecycle transition: idle -> downloading triggers full refresh once.
                dm.state["is_downloading"] = True
                dm.state["progress"] = 0.1
                dm.state["status_text"] = "Downloading 10%"
                dm.state["error"] = None
                dm.state["success"] = False
                dm.state["status"] = DownloadState.DOWNLOADING
                modal._poll_download_status()
                assert mock_refresh_ui.call_count == 1
                assert mock_refresh_app.call_count == 1

                # Progress-only ticks update #progress-bar and #lbl-progress-status but skip full refresh.
                for prog, text in (
                    (0.35, "Downloading 35%"),
                    (0.70, "Downloading 70%"),
                ):
                    dm.state["progress"] = prog
                    dm.state["status_text"] = text
                    modal._poll_download_status()

                    pb = modal.query_one("#progress-bar", ProgressBar)
                    lbl = modal.query_one("#lbl-progress-status", Label)
                    assert pb.progress == pytest.approx(prog * 100.0)
                    assert text in str(lbl.render())
                    assert mock_refresh_ui.call_count == 1
                    assert mock_refresh_app.call_count == 1

                # Lifecycle transition: downloading -> completed triggers full refresh again.
                dm.state["is_downloading"] = False
                dm.state["progress"] = 1.0
                dm.state["status_text"] = "Download complete!"
                dm.state["error"] = None
                dm.state["success"] = True
                dm.state["status"] = DownloadState.COMPLETED
                modal._poll_download_status()
                assert mock_refresh_ui.call_count == 2
                assert mock_refresh_app.call_count == 2

    asyncio.run(_test())


def test_model_registry_caches_find_spec_probes_across_calls(monkeypatch):
    """inspect_easyocr_runtime_state and inspect_whisper_runtime_state cache find_spec probes per sys.path."""
    import importlib.util
    import sys

    from app.core import model_registry

    calls: list[str] = []

    def fake_find_spec(name: str):
        calls.append(name)
        return None

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    with model_registry._PACKAGE_SPEC_LOCK:
        model_registry._PACKAGE_SPEC_CACHE.clear()

    model_registry.inspect_easyocr_runtime_state()
    model_registry.inspect_easyocr_runtime_state()
    model_registry.inspect_whisper_runtime_state()
    model_registry.inspect_whisper_runtime_state()

    assert calls == ["easyocr", "whisper"]

    # Changing sys.path invalidates the cache key and triggers a fresh probe.
    monkeypatch.setattr(sys, "path", [*sys.path, "/nonexistent-sortify-cache-test"])
    model_registry.inspect_easyocr_runtime_state()
    model_registry.inspect_whisper_runtime_state()

    assert calls == ["easyocr", "whisper", "easyocr", "whisper"]


async def _wait_for_screen_type(app, pilot, screen_type, max_steps: int = 20):
    """Pause until app.screen is a mounted instance of screen_type."""
    for _ in range(max_steps):
        await pilot.pause(0.05)
        if isinstance(app.screen, screen_type) and app.screen.is_mounted:
            return app.screen
    raise AssertionError(
        f"Expected mounted screen {screen_type.__name__}, got {type(app.screen).__name__}"
    )


def test_unsaved_model_manager_modal_accessibility_audit() -> None:
    """UnsavedModelManagerModal passes WCAG 2.1 accessibility inspection."""
    from app.ui.modals.models import UnsavedModelManagerModal

    modal = UnsavedModelManagerModal()
    violations = inspect_tui_component(modal)
    assert len(violations) == 0, f"Accessibility violations found: {violations}"


def test_model_manager_clean_close_skips_prompt_and_excludes_ephemeral_controls(
    tmp_path,
) -> None:
    """Clean close and edits to excluded ephemeral controls dismiss directly without prompting."""
    from textual.widgets import Button, Checkbox

    from app.ui.modals.models import UnsavedModelManagerModal

    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        settings.AI_CONSENT_GRANTED = False
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        async with app.run_test(size=(100, 36)) as pilot:
            # 1) Clean close via Escape
            app.action_open_model_manager()
            modal = await _wait_for_screen_type(app, pilot, ModelManagerModal)
            assert len(modal._baseline_snapshot) == 10
            assert modal._has_unsaved_changes() is False

            await pilot.press("escape")
            for _ in range(10):
                await pilot.pause(0.05)
                if not isinstance(app.screen, ModelManagerModal):
                    break
            assert not isinstance(app.screen, ModelManagerModal)
            assert not isinstance(app.screen, UnsavedModelManagerModal)

            # 2) Excluded ephemeral controls (#chk-prefetch-without-runtime, #input-offline-zip)
            dismissed: list[object] = []
            app.push_screen(
                ModelManagerModal(settings),
                lambda res: dismissed.append(res),
            )
            modal = await _wait_for_screen_type(app, pilot, ModelManagerModal)

            modal.query_one("#chk-prefetch-without-runtime", Checkbox).value = True
            modal.query_one("#input-offline-zip", Input).value = str(
                tmp_path / "offline_bundle.zip"
            )
            await pilot.pause(0.05)
            assert modal._has_unsaved_changes() is False

            modal.query_one("#btn-close", Button).press()
            for _ in range(10):
                await pilot.pause(0.05)
                if dismissed:
                    break
            assert not isinstance(app.screen, ModelManagerModal)
            assert not isinstance(app.screen, UnsavedModelManagerModal)
            assert dismissed == [{"changed": False, "fields": []}]

    asyncio.run(_test())


def test_model_manager_dirty_close_prompts_keep_editing_and_discard_reverts_staged_consent(
    tmp_path,
) -> None:
    """Dirty close prompts on Escape/#btn-close; Keep Editing preserves edits; Discard leaves staged AI consent unchanged."""
    from textual.widgets import Button, Switch

    from app.ui.modals.models import UnsavedModelManagerModal

    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        settings.AI_CONSENT_GRANTED = False
        dismissed: list[object] = []
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        async with app.run_test(size=(100, 36)) as pilot:
            app.push_screen(
                ModelManagerModal(settings),
                lambda res: dismissed.append(res),
            )
            modal = await _wait_for_screen_type(app, pilot, ModelManagerModal)

            # Toggle AI consent (staged in memory, NOT persisted yet) and edit a path
            modal.query_one("#switch-ai-consent", Switch).value = True
            await pilot.pause(0.05)
            assert settings.AI_CONSENT_GRANTED is False
            assert modal._has_unsaved_changes() is True

            unsaved_gguf = str(tmp_path / "unsaved.gguf")
            modal.query_one("#input-gguf-path", Input).value = unsaved_gguf
            await pilot.pause(0.05)
            assert modal._has_unsaved_changes() is True

            # Pressing Escape opens UnsavedModelManagerModal
            await pilot.press("escape")
            confirm = await _wait_for_screen_type(app, pilot, UnsavedModelManagerModal)

            # Clicking Keep Editing returns to ModelManagerModal with edits intact
            confirm.query_one("#btn-keep-editing", Button).press()
            modal = await _wait_for_screen_type(app, pilot, ModelManagerModal)
            assert modal.query_one("#input-gguf-path", Input).value == unsaved_gguf
            assert modal.query_one("#switch-ai-consent", Switch).value is True
            assert dismissed == []

            # Pressing Escape on UnsavedModelManagerModal also keeps editing
            await pilot.press("escape")
            await _wait_for_screen_type(app, pilot, UnsavedModelManagerModal)
            await pilot.press("escape")
            modal = await _wait_for_screen_type(app, pilot, ModelManagerModal)
            assert modal.query_one("#input-gguf-path", Input).value == unsaved_gguf

            # Clicking #btn-close opens prompt; Discard Changes leaves AI_CONSENT_GRANTED and paths unchanged
            modal.query_one("#btn-close", Button).press()
            confirm = await _wait_for_screen_type(app, pilot, UnsavedModelManagerModal)
            confirm.query_one("#btn-discard-changes", Button).press()
            for _ in range(15):
                await pilot.pause(0.05)
                if dismissed:
                    break

            assert not isinstance(app.screen, ModelManagerModal)
            assert not isinstance(app.screen, UnsavedModelManagerModal)
            assert dismissed == [{"changed": False, "fields": []}]
            assert settings.AI_CONSENT_GRANTED is False
            assert settings.GENERATIVE_MODEL_PATH == ""

    asyncio.run(_test())


def test_model_manager_save_and_close_persists_both_columns_and_dismisses(
    tmp_path,
) -> None:
    """Save & Close saves dirty left-column path and right-column provisioning fields and dismisses."""
    from textual.widgets import Button, Select

    from app.ui.modals.models import UnsavedModelManagerModal

    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    gguf_file = tmp_path / "model.gguf"
    gguf_file.write_bytes(b"GGUF")

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        settings.AI_CONSENT_GRANTED = True
        dismissed: list[object] = []
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        async with app.run_test(size=(100, 36)) as pilot:
            app.push_screen(
                ModelManagerModal(settings),
                lambda res: dismissed.append(res),
            )
            modal = await _wait_for_screen_type(app, pilot, ModelManagerModal)

            modal.query_one("#input-gguf-path", Input).value = str(gguf_file)
            modal.query_one(
                "#input-trusted-hosts", Input
            ).value = "models.corp.internal"
            modal.query_one(
                "#input-model-url", Input
            ).value = "https://models.corp.internal/onnx/model.onnx"
            modal.query_one("#select-advisory-policy", Select).value = "permissive"
            await pilot.pause(0.05)
            assert modal._has_unsaved_changes() is True

            modal.query_one("#btn-close", Button).press()
            confirm = await _wait_for_screen_type(app, pilot, UnsavedModelManagerModal)
            confirm.query_one("#btn-save-and-close", Button).press()
            for _ in range(15):
                await pilot.pause(0.05)
                if dismissed:
                    break

            assert not isinstance(app.screen, ModelManagerModal)
            assert not isinstance(app.screen, UnsavedModelManagerModal)
            assert settings.GENERATIVE_MODEL_PATH == str(gguf_file)
            assert settings.TRUSTED_MODEL_HOSTS == ["models.corp.internal"]
            assert settings.MODEL_URL == "https://models.corp.internal/onnx/model.onnx"
            assert settings.SECURITY_ADVISORY_FALLBACK_POLICY == "permissive"
            assert len(dismissed) == 1
            payload = dismissed[0]
            assert isinstance(payload, dict)
            assert payload["changed"] is True
            assert "GENERATIVE_MODEL_PATH" in payload["fields"]
            assert "MODEL_URL" in payload["fields"]
            assert "TRUSTED_MODEL_HOSTS" in payload["fields"]
            assert "SECURITY_ADVISORY_FALLBACK_POLICY" in payload["fields"]

    asyncio.run(_test())


def test_model_manager_save_and_close_validation_failure_keeps_modal_open(
    tmp_path,
) -> None:
    """Save & Close validation failure on either or both columns keeps ModelManagerModal open with inline errors."""
    from textual.widgets import Button

    from app.ui.modals.models import UnsavedModelManagerModal

    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        settings.AI_CONSENT_GRANTED = True
        dismissed: list[object] = []
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        async with app.run_test(size=(100, 36)) as pilot:
            app.push_screen(
                ModelManagerModal(settings),
                lambda res: dismissed.append(res),
            )
            modal = await _wait_for_screen_type(app, pilot, ModelManagerModal)

            # Enter invalid values in both columns
            modal.query_one("#input-gguf-path", Input).value = "../escape/model.gguf"
            modal.query_one(
                "#input-model-url", Input
            ).value = "http://insecure.example.com/model.onnx"
            await pilot.pause(0.05)

            await pilot.press("escape")
            confirm = await _wait_for_screen_type(app, pilot, UnsavedModelManagerModal)
            confirm.query_one("#btn-save-and-close", Button).press()
            modal = await _wait_for_screen_type(app, pilot, ModelManagerModal)
            await pilot.pause(0.05)

            # Modal must remain open with inline validation labels visible on both columns
            assert isinstance(app.screen, ModelManagerModal)
            assert dismissed == []
            lbl_gguf = modal.query_one("#lbl-gguf-validation", Label)
            lbl_url = modal.query_one("#lbl-model-url-validation", Label)
            assert lbl_gguf.display is True
            assert "Invalid:" in str(lbl_gguf.content)
            assert lbl_url.display is True
            assert "Invalid:" in str(lbl_url.content)

    asyncio.run(_test())


def test_model_manager_partial_save_after_start_download_keeps_paths_dirty(
    tmp_path,
) -> None:
    """Starting a download saves right-column provisioning while left-column path edits still prompt on close."""
    from textual.widgets import Button, Checkbox

    from app.ui.modals.models import UnsavedModelManagerModal

    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    gguf_file = tmp_path / "local.gguf"
    gguf_file.write_bytes(b"GGUF")

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        settings.AI_CONSENT_GRANTED = True
        dismissed: list[object] = []
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        async with app.run_test(size=(100, 36)) as pilot:
            app.push_screen(
                ModelManagerModal(settings),
                lambda res: dismissed.append(res),
            )
            modal = await _wait_for_screen_type(app, pilot, ModelManagerModal)

            # Edit both left-column path and right-column provisioning
            modal.query_one("#input-gguf-path", Input).value = str(gguf_file)
            modal.query_one(
                "#input-trusted-hosts", Input
            ).value = "models.corp.internal"
            modal.query_one(
                "#input-model-url", Input
            ).value = "https://models.corp.internal/onnx/model.onnx"
            modal.query_one("#chk-prefetch-without-runtime", Checkbox).value = True
            await pilot.pause(0.05)

            with patch.object(DownloadManager, "start_download"):
                modal.action_start_download()
                await pilot.pause(0.05)

            # Right-column provisioning is now saved and clean, but left-column path is still dirty
            assert settings.MODEL_URL == "https://models.corp.internal/onnx/model.onnx"
            assert settings.GENERATIVE_MODEL_PATH == ""
            assert modal._has_unsaved_changes() is True

            # Closing still prompts because left-column path edit is unsaved
            await pilot.press("escape")
            confirm = await _wait_for_screen_type(app, pilot, UnsavedModelManagerModal)
            confirm.query_one("#btn-save-and-close", Button).press()
            for _ in range(15):
                await pilot.pause(0.05)
                if dismissed:
                    break

            assert not isinstance(app.screen, ModelManagerModal)
            assert settings.GENERATIVE_MODEL_PATH == str(gguf_file)
            assert len(dismissed) == 1

    asyncio.run(_test())


def test_model_manager_action_close_without_active_app_dismisses_immediately() -> None:
    """In isolated unit tests without an active app, action_close falls back to immediate dismissal."""
    settings = AppSettings()
    modal = ModelManagerModal(settings=settings)
    dismissed: list[object] = []

    with (
        patch.object(modal, "_has_unsaved_changes", return_value=True),
        patch.object(modal, "announce"),
        patch.object(modal, "dismiss", side_effect=lambda res: dismissed.append(res)),
    ):
        modal.action_close()

    assert dismissed == [{"changed": False, "fields": []}]


def test_unsaved_settings_modal_copy_clarifies_saved_model_manager_changes(
    tmp_path,
) -> None:
    """UnsavedSettingsModal #lbl-unsaved-info clarifies that saved Model Manager changes are already applied."""
    from textual.widgets import Static

    from app.ui.modals.settings import UnsavedSettingsModal

    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )
        async with app.run_test(size=(100, 36)) as pilot:
            app.push_screen(UnsavedSettingsModal())
            confirm = await _wait_for_screen_type(app, pilot, UnsavedSettingsModal)
            info_text = str(confirm.query_one("#lbl-unsaved-info", Static).content)
            assert (
                "Saved changes made in Model Manager are already applied." in info_text
            )

    asyncio.run(_test())


def test_model_manager_ctrl_s_saves_paths_provisioning_and_staged_consent(
    tmp_path,
) -> None:
    """Pressing Ctrl+S validates and persists local paths, provisioning settings, and staged AI consent together."""
    from textual.widgets import Select, Switch

    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    gguf_file = tmp_path / "model.gguf"
    gguf_file.write_bytes(b"GGUF")
    mirror_url = "https://models.corp.internal/onnx/model.onnx"

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        settings.AI_CONSENT_GRANTED = False
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        async with app.run_test(size=(100, 36)) as pilot:
            app.action_open_model_manager()
            modal = await _wait_for_screen_type(app, pilot, ModelManagerModal)

            modal.query_one("#switch-ai-consent", Switch).value = True
            modal.query_one("#input-gguf-path", Input).value = str(gguf_file)
            modal.query_one(
                "#input-trusted-hosts", Input
            ).value = "models.corp.internal"
            modal.query_one("#input-model-url", Input).value = mirror_url
            modal.query_one("#select-advisory-policy", Select).value = "permissive"
            await pilot.pause(0.05)

            assert settings.AI_CONSENT_GRANTED is False
            assert modal._has_unsaved_changes() is True

            await pilot.press("ctrl+s")
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            assert modal._has_unsaved_changes() is False
            assert settings.AI_CONSENT_GRANTED is True
            assert settings.GENERATIVE_MODEL_PATH == str(gguf_file)
            assert settings.MODEL_URL == mirror_url
            assert settings.TRUSTED_MODEL_HOSTS == ["models.corp.internal"]
            assert settings.SECURITY_ADVISORY_FALLBACK_POLICY == "permissive"

            reloaded = AppSettings(filepath=settings_path)
            assert reloaded.AI_CONSENT_GRANTED is True
            assert reloaded.GENERATIVE_MODEL_PATH == str(gguf_file)
            assert reloaded.MODEL_URL == mirror_url

    asyncio.run(_test())


def test_model_manager_browse_buttons_populate_inputs_and_fallback_on_error(
    tmp_path,
) -> None:
    """Native Browse buttons populate all 5 local path inputs and fall back to manual input on NativeDialogError."""
    from textual.widgets import Button

    from app.core.native_dialog import NativeDialogError

    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    chosen_gguf = str(tmp_path / "picked.gguf")
    chosen_ocr = str(tmp_path / "picked_ocr_dir")
    chosen_whisper = str(tmp_path / "bin" / "whisper")
    chosen_ffmpeg = str(tmp_path / "bin" / "ffmpeg")
    chosen_zip = str(tmp_path / "offline_bundle.zip")

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        async with app.run_test(size=(100, 36)) as pilot:
            app.action_open_model_manager()
            modal = await _wait_for_screen_type(app, pilot, ModelManagerModal)

            # 1) Directory picker for EasyOCR
            with patch(
                "app.core.native_dialog.select_native_directory",
                return_value=chosen_ocr,
            ) as mock_dir:
                modal.query_one("#btn-browse-easyocr", Button).press()
                await pilot.pause(0.05)
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)
                mock_dir.assert_called_once()
                assert modal.query_one("#input-easyocr-dir", Input).value == chosen_ocr

            # 2) File pickers for GGUF, Whisper, FFmpeg, and Offline Zip with expected extensions
            file_cases = (
                ("#btn-browse-gguf", "#input-gguf-path", chosen_gguf, (".gguf",)),
                ("#btn-browse-whisper", "#input-whisper-cmd", chosen_whisper, ()),
                ("#btn-browse-ffmpeg", "#input-ffmpeg-path", chosen_ffmpeg, ()),
                (
                    "#btn-browse-offline-zip",
                    "#input-offline-zip",
                    chosen_zip,
                    (".zip",),
                ),
            )
            for btn_id, inp_id, picked_path, expected_exts in file_cases:
                with patch(
                    "app.core.native_dialog.select_native_file",
                    return_value=picked_path,
                ) as mock_file:
                    modal.query_one(btn_id, Button).press()
                    await pilot.pause(0.05)
                    await app.workers.wait_for_complete()
                    await pilot.pause(0.05)
                    mock_file.assert_called_once()
                    assert mock_file.call_args.kwargs["extensions"] == expected_exts
                    assert modal.query_one(inp_id, Input).value == picked_path

            # 3) NativeDialogError shows inline warning and focuses manual input without crashing
            with patch(
                "app.core.native_dialog.select_native_file",
                side_effect=NativeDialogError("No display"),
            ):
                modal.query_one("#btn-browse-offline-zip", Button).press()
                await pilot.pause(0.05)
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)
                lbl_warn = modal.query_one("#lbl-offline-zip-validation", Label)
                assert lbl_warn.display is True
                assert "no display" in str(lbl_warn.content).lower()
                assert modal.focused is modal.query_one("#input-offline-zip", Input)

    asyncio.run(_test())


def test_model_manager_offline_zip_enter_submits_hydration(tmp_path) -> None:
    """Pressing Enter inside #input-offline-zip triggers offline zip hydration."""
    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    zip_path = str(tmp_path / "offline_bundle.zip")

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        async with app.run_test(size=(100, 36)) as pilot:
            app.action_open_model_manager()
            modal = await _wait_for_screen_type(app, pilot, ModelManagerModal)

            inp_zip = modal.query_one("#input-offline-zip", Input)
            inp_zip.value = zip_path
            inp_zip.focus()
            await pilot.pause(0.05)

            with patch(
                "app.core.offline_loader.OfflineModelLoader.hydrate_sidecar_models",
                return_value=True,
            ) as mock_hydrate:
                await pilot.press("enter")
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)
                mock_hydrate.assert_called_once()
                assert mock_hydrate.call_args.kwargs["sidecar_zip_path"] == zip_path

    asyncio.run(_test())


def test_model_manager_retry_download_commits_staged_ai_consent(tmp_path) -> None:
    """Clicking Retry Download after toggling AI consent on commits staged consent before downloading."""
    from textual.widgets import Checkbox, Switch

    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async def _test() -> None:
        settings = AppSettings(filepath=settings_path)
        settings.AI_CONSENT_GRANTED = False
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        async with app.run_test(size=(100, 36)) as pilot:
            app.action_open_model_manager()
            modal = await _wait_for_screen_type(app, pilot, ModelManagerModal)

            modal.query_one("#switch-ai-consent", Switch).value = True
            modal.query_one("#chk-prefetch-without-runtime", Checkbox).value = True
            await pilot.pause(0.05)
            assert settings.AI_CONSENT_GRANTED is False

            with patch.object(DownloadManager, "start_download") as mock_start:
                modal.action_retry_download()
                await pilot.pause(0.05)
                mock_start.assert_called_once()
                assert settings.AI_CONSENT_GRANTED is True
                assert AppSettings(filepath=settings_path).AI_CONSENT_GRANTED is True

    asyncio.run(_test())
