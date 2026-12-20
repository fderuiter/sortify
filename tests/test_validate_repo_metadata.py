"""Unit tests for scripts/validate_repo_metadata.py."""

from __future__ import annotations

import json
import struct
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from scripts.validate_repo_metadata import (
    DEFAULT_METADATA_PATH,
    PNG_SIGNATURE,
    apply_metadata,
    audit_live_metadata,
    format_metadata_preflight_report,
    inspect_custom_opengraph_status,
    load_metadata_file,
    main,
    preflight_repository_metadata,
    read_png_dimensions,
    validate_metadata_payload,
)


def _write_minimal_png(path: Path, width: int, height: int) -> None:
    """Write a minimal valid PNG header with an IHDR chunk of the requested dimensions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    header = PNG_SIGNATURE + struct.pack(">I4s", len(ihdr_data), b"IHDR") + ihdr_data
    path.write_bytes(header)


def _valid_manifest() -> dict[str, Any]:
    return {
        "description": "Local, offline-first Python file organizer with rules, clustering, and undo.",
        "homepage": "https://fderuiter.github.io/sortify/",
        "topics": [
            "automation",
            "cli",
            "document-clustering",
            "file-organizer",
            "offline-first",
            "python",
            "textual",
            "tui",
        ],
        "social_preview": {
            "path": "docs/assets/social-preview.png",
            "width": 1280,
            "height": 640,
        },
    }


def test_canonical_manifest_and_social_preview_pass_offline_check(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The tracked .github/repository-metadata.json and docs/assets/social-preview.png pass --check."""
    payload, errors = load_metadata_file(DEFAULT_METADATA_PATH)
    assert errors == []
    assert payload is not None
    assert payload["homepage"] == "https://fderuiter.github.io/sortify/"
    assert 8 <= len(payload["topics"]) <= 15
    assert payload["social_preview"] == {
        "path": "docs/assets/social-preview.png",
        "width": 1280,
        "height": 640,
    }
    assert main(["--check"]) == 0
    assert "OK: verified repository metadata manifest" in capsys.readouterr().out


def test_validate_metadata_payload_rejects_invalid_fields_and_png(
    tmp_path: Path,
) -> None:
    """Offline validation catches placeholder descriptions, bad topics, non-HTTPS homepage, and bad PNGs."""
    _write_minimal_png(tmp_path / "docs/assets/social-preview.png", 1280, 640)
    assert validate_metadata_payload(_valid_manifest(), repo_root=tmp_path) == []

    # Placeholder description and too-long description
    placeholder = {
        **_valid_manifest(),
        "description": "auto-file-sorting program of sorts.",
    }
    assert any(
        "placeholder" in err
        for err in validate_metadata_payload(placeholder, repo_root=tmp_path)
    )

    too_long = {**_valid_manifest(), "description": "x" * 351}
    assert any(
        "exceeds GitHub limit of 350" in err
        for err in validate_metadata_payload(too_long, repo_root=tmp_path)
    )

    # Non-HTTPS homepage
    bad_hp = {**_valid_manifest(), "homepage": "http://example.com"}
    assert any(
        "https://" in err
        for err in validate_metadata_payload(bad_hp, repo_root=tmp_path)
    )

    # Bad topics: uppercase, underscore, >50 chars, duplicate, >20 count
    bad_topics = {
        **_valid_manifest(),
        "topics": ["Python", "file_sorter", "a" * 51, "cli", "cli"],
    }
    topic_errors = validate_metadata_payload(bad_topics, repo_root=tmp_path)
    assert len(topic_errors) >= 4

    too_many_topics = {**_valid_manifest(), "topics": [f"tag-{i}" for i in range(21)]}
    assert any(
        "exceeding GitHub limit of 20" in err
        for err in validate_metadata_payload(too_many_topics, repo_root=tmp_path)
    )

    # Wrong PNG dimensions
    _write_minimal_png(tmp_path / "docs/assets/wrong.png", 800, 400)
    wrong_dim = {
        **_valid_manifest(),
        "social_preview": {
            "path": "docs/assets/wrong.png",
            "width": 1280,
            "height": 640,
        },
    }
    assert any(
        "800x400, expected 1280x640" in err
        for err in validate_metadata_payload(wrong_dim, repo_root=tmp_path)
    )

    # Corrupt PNG
    corrupt_png = tmp_path / "docs/assets/corrupt.png"
    corrupt_png.write_bytes(b"not-a-png")
    with pytest.raises(ValueError, match="bad signature"):
        read_png_dimensions(corrupt_png)

    # Path traversal outside repo_root
    escape = {
        **_valid_manifest(),
        "social_preview": {
            "path": "../outside.png",
            "width": 1280,
            "height": 640,
        },
    }
    assert any(
        "escapes repository root" in err
        for err in validate_metadata_payload(escape, repo_root=tmp_path)
    )


def test_apply_dry_run_and_main_ref_guard(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--apply --dry-run prints planned PATCH/PUT payloads without mutating GitHub; --apply enforces main ref."""
    assert main(["--dry-run"]) == 1
    assert "--dry-run requires --apply" in capsys.readouterr().err

    assert main(["--apply", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "DRY-RUN (dry-run:plan)" in out
    assert '"patch_repo"' in out
    assert '"put_topics"' in out

    # Non-main ref is rejected fail-closed before any HTTP call
    session = MagicMock()
    action, payload, errors = apply_metadata(
        "fderuiter/sortify",
        token="tok",
        metadata_path=DEFAULT_METADATA_PATH,
        github_ref="refs/heads/feature-branch",
        session=session,
    )
    assert action == "error"
    assert payload is None
    assert any("restricted to 'refs/heads/main'" in err for err in errors)
    session.patch.assert_not_called()
    session.put.assert_not_called()


def test_apply_metadata_reconciles_via_app_token_and_verifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--apply mints an administration:write App token, PATCHes repo, PUTs topics, and verifies live state."""
    canonical = json.loads(DEFAULT_METADATA_PATH.read_text(encoding="utf-8"))
    captured_perms: dict[str, Any] = {}

    def _fake_resolve(
        owner: str,
        repo: str,
        *,
        permissions: dict[str, str] | None = None,
        require_app_token: bool = False,
        **_kwargs: Any,
    ) -> str:
        captured_perms["owner"] = owner
        captured_perms["repo"] = repo
        captured_perms["permissions"] = permissions
        captured_perms["require_app_token"] = require_app_token
        return "ghs_minted_app_token"

    monkeypatch.setattr(
        "scripts.validate_repo_metadata.resolve_github_app_token",
        _fake_resolve,
    )

    session = MagicMock()
    patch_resp = MagicMock()
    put_resp = MagicMock()
    get_resp = MagicMock()
    get_resp.json.return_value = {
        "description": canonical["description"],
        "homepage": canonical["homepage"],
        "topics": canonical["topics"],
    }
    session.patch.return_value = patch_resp
    session.put.return_value = put_resp
    session.get.return_value = get_resp

    action, planned, errors = apply_metadata(
        "fderuiter/sortify",
        metadata_path=DEFAULT_METADATA_PATH,
        app_id="12345",
        app_private_key="fake-pem",
        require_app_token=True,
        github_ref="refs/heads/main",
        session=session,
    )

    assert errors == []
    assert action == "updated"
    assert planned is not None
    assert captured_perms == {
        "owner": "fderuiter",
        "repo": "sortify",
        "permissions": {"administration": "write"},
        "require_app_token": True,
    }
    session.patch.assert_called_once()
    assert (
        session.patch.call_args.args[0]
        == "https://api.github.com/repos/fderuiter/sortify"
    )
    assert session.patch.call_args.kwargs["json"] == {
        "description": canonical["description"],
        "homepage": canonical["homepage"],
    }
    session.put.assert_called_once()
    assert (
        session.put.call_args.args[0]
        == "https://api.github.com/repos/fderuiter/sortify/topics"
    )
    assert session.put.call_args.kwargs["json"] == {"names": canonical["topics"]}


def test_audit_live_metadata_detects_drift_and_opengraph_status() -> None:
    """--live verifies description, homepage, topics, and custom OpenGraph image (GraphQL and HTML fallback)."""
    canonical = json.loads(DEFAULT_METADATA_PATH.read_text(encoding="utf-8"))

    # 1. Fully compliant via GraphQL
    ok_session = MagicMock()
    repo_ok = MagicMock()
    repo_ok.json.return_value = {
        "description": canonical["description"],
        "homepage": canonical["homepage"],
        "topics": list(reversed(canonical["topics"])),
    }
    gql_ok = MagicMock()
    gql_ok.status_code = 200
    gql_ok.json.return_value = {
        "data": {
            "repository": {
                "usesCustomOpenGraphImage": True,
                "openGraphImageUrl": "https://repository-images.githubusercontent.com/12345/custom-hash",
            }
        }
    }
    ok_session.get.return_value = repo_ok
    ok_session.post.return_value = gql_ok

    assert (
        audit_live_metadata(
            "fderuiter/sortify",
            "tok",
            metadata_path=DEFAULT_METADATA_PATH,
            session=ok_session,
        )
        == []
    )

    # 2. Drifted metadata + default OpenGraph image
    drift_session = MagicMock()
    repo_drift = MagicMock()
    repo_drift.json.return_value = {
        "description": "auto-file-sorting program of sorts.",
        "homepage": "",
        "topics": [],
    }
    gql_default = MagicMock()
    gql_default.status_code = 200
    gql_default.json.return_value = {
        "data": {
            "repository": {
                "usesCustomOpenGraphImage": False,
                "openGraphImageUrl": "https://opengraph.githubassets.com/abc/fderuiter/sortify",
            }
        }
    }
    drift_session.get.return_value = repo_drift
    drift_session.post.return_value = gql_default

    drift_errors = audit_live_metadata(
        "fderuiter/sortify",
        "tok",
        metadata_path=DEFAULT_METADATA_PATH,
        session=drift_session,
    )
    assert len(drift_errors) == 4
    assert any("description drift" in e for e in drift_errors)
    assert any("homepage drift" in e for e in drift_errors)
    assert any("topics drift" in e for e in drift_errors)
    assert any("Settings > General > Social preview" in e for e in drift_errors)

    # 3. Unauthenticated HTML og:image fallback (default vs custom)
    html_default_session = MagicMock()
    page_default = MagicMock()
    page_default.text = (
        '<html><head><meta content="https://opengraph.githubassets.com/xyz/fderuiter/sortify" '
        'property="og:image" /></head></html>'
    )
    html_default_session.get.return_value = page_default
    uses_custom, detail = inspect_custom_opengraph_status(
        "fderuiter/sortify", None, session=html_default_session
    )
    assert uses_custom is False
    assert "opengraph.githubassets.com" in detail

    html_custom_session = MagicMock()
    page_custom = MagicMock()
    page_custom.text = (
        '<html><head><meta property="og:image" '
        'content="https://repository-images.githubusercontent.com/12345/card" /></head></html>'
    )
    html_custom_session.get.return_value = page_custom
    uses_custom_ok, custom_detail = inspect_custom_opengraph_status(
        "fderuiter/sortify", None, session=html_custom_session
    )
    assert uses_custom_ok is True
    assert "repository-images.githubusercontent.com" in custom_detail


def test_preflight_repository_metadata_reports_drift_has_issues_and_recovery_steps(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--preflight reports live description, homepage, topic drift, OpenGraph, has_issues, and recovery steps."""
    canonical = json.loads(DEFAULT_METADATA_PATH.read_text(encoding="utf-8"))

    # 1. Compliant live metadata + custom OpenGraph + has_issues=true -> exits 0
    ok_session = MagicMock()
    repo_ok = MagicMock()
    repo_ok.json.return_value = {
        "description": canonical["description"],
        "homepage": canonical["homepage"],
        "topics": list(reversed(canonical["topics"])),
        "has_issues": True,
    }
    gql_ok = MagicMock()
    gql_ok.status_code = 200
    gql_ok.json.return_value = {
        "data": {
            "repository": {
                "usesCustomOpenGraphImage": True,
                "openGraphImageUrl": "https://repository-images.githubusercontent.com/12345/custom-card",
            }
        }
    }
    ok_session.get.return_value = repo_ok
    ok_session.post.return_value = gql_ok

    ok_report = preflight_repository_metadata(
        "fderuiter/sortify",
        "tok",
        metadata_path=DEFAULT_METADATA_PATH,
        session=ok_session,
    )
    assert ok_report["live_metadata_ok"] is True
    assert ok_report["description_ok"] is True
    assert ok_report["homepage_ok"] is True
    assert ok_report["topics_ok"] is True
    assert ok_report["custom_opengraph_ok"] is True
    assert ok_report["has_issues"] is True
    assert ok_report["errors"] == []
    assert ok_report["recovery_steps"] == []

    ok_formatted = format_metadata_preflight_report(ok_report)
    assert "Repository Metadata Preflight (`fderuiter/sortify`)" in ok_formatted
    assert "compliant" in ok_formatted
    assert "has_issues: true" in ok_formatted
    assert "custom image configured" in ok_formatted

    monkeypatch.setattr(
        "scripts.validate_repo_metadata.preflight_repository_metadata",
        lambda repo, token, metadata_path=DEFAULT_METADATA_PATH: ok_report,
    )
    assert main(["--preflight", "--repo", "fderuiter/sortify"]) == 0
    ok_cli = capsys.readouterr()
    assert (
        "OK: verified repository metadata preflight (fderuiter/sortify)." in ok_cli.out
    )
    assert ok_cli.err == ""

    # 2. Drifted metadata + default OpenGraph + has_issues=false -> exits 1 with recovery steps
    drift_session = MagicMock()
    repo_drift = MagicMock()
    repo_drift.json.return_value = {
        "description": "auto-file-sorting program of sorts.",
        "homepage": "https://example.com/",
        "topics": ["python", "legacy-topic"],
        "has_issues": False,
    }
    gql_default = MagicMock()
    gql_default.status_code = 200
    gql_default.json.return_value = {
        "data": {
            "repository": {
                "usesCustomOpenGraphImage": False,
                "openGraphImageUrl": "https://opengraph.githubassets.com/abc/fderuiter/sortify",
            }
        }
    }
    drift_session.get.return_value = repo_drift
    drift_session.post.return_value = gql_default

    drift_report = preflight_repository_metadata(
        "fderuiter/sortify",
        "tok",
        metadata_path=DEFAULT_METADATA_PATH,
        session=drift_session,
    )
    assert drift_report["live_metadata_ok"] is False
    assert drift_report["description_ok"] is False
    assert drift_report["homepage_ok"] is False
    assert drift_report["topics_ok"] is False
    assert drift_report["custom_opengraph_ok"] is False
    assert drift_report["has_issues"] is False
    assert "legacy-topic" in drift_report["extra_topics"]
    assert "offline-first" in drift_report["missing_topics"]
    assert len(drift_report["errors"]) == 4
    assert any("METADATA_SYNC_APP_ID" in s for s in drift_report["recovery_steps"])
    assert any("RULESET_SYNC_APP_ID" in s for s in drift_report["recovery_steps"])
    assert any("task=metadata-sync" in s for s in drift_report["recovery_steps"])
    assert any(
        "Settings > General > Social preview" in s
        for s in drift_report["recovery_steps"]
    )

    drift_formatted = format_metadata_preflight_report(drift_report)
    assert "drifted or incomplete" in drift_formatted
    assert "has_issues: false" in drift_formatted
    assert (
        drift_report["opengraph_detail"]
        == "https://opengraph.githubassets.com/abc/fderuiter/sortify"
    )
    assert (
        f"default GitHub card ({drift_report['opengraph_detail']})" in drift_formatted
    )
    assert "Admin Recovery Steps (`metadata-sync`)" in drift_formatted

    monkeypatch.setattr(
        "scripts.validate_repo_metadata.preflight_repository_metadata",
        lambda repo, token, metadata_path=DEFAULT_METADATA_PATH: drift_report,
    )
    assert main(["--preflight", "--repo", "fderuiter/sortify"]) == 1
    drift_cli = capsys.readouterr()
    assert "Repository Metadata Preflight" in drift_cli.out
    assert "METADATA_SYNC_APP_ID" in drift_cli.out
    assert (
        "ERROR: metadata preflight (fderuiter/sortify): description drift"
        in drift_cli.err
    )

    # 3. API metadata matches, only OpenGraph is default -> exits 1 with social preview step only
    og_only_session = MagicMock()
    repo_match = MagicMock()
    repo_match.json.return_value = {
        "description": canonical["description"],
        "homepage": canonical["homepage"],
        "topics": canonical["topics"],
        "has_issues": True,
    }
    og_only_session.get.return_value = repo_match
    og_only_session.post.return_value = gql_default
    og_only_report = preflight_repository_metadata(
        "fderuiter/sortify",
        "tok",
        metadata_path=DEFAULT_METADATA_PATH,
        session=og_only_session,
    )
    assert og_only_report["live_metadata_ok"] is False
    assert og_only_report["description_ok"] is True
    assert og_only_report["homepage_ok"] is True
    assert og_only_report["topics_ok"] is True
    assert og_only_report["custom_opengraph_ok"] is False
    assert not any(
        "METADATA_SYNC_APP_ID" in s for s in og_only_report["recovery_steps"]
    )
    assert any(
        "Settings > General > Social preview" in s
        for s in og_only_report["recovery_steps"]
    )

    # 4. API error -> graceful unknown has_issues and non-zero exit
    err_session = MagicMock()
    err_session.get.side_effect = OSError("network unreachable")
    err_session.post.side_effect = OSError("network unreachable")
    err_report = preflight_repository_metadata(
        "fderuiter/sortify",
        "tok",
        metadata_path=DEFAULT_METADATA_PATH,
        session=err_session,
    )
    assert err_report["live_metadata_ok"] is False
    assert err_report["has_issues"] is None
    assert err_report["api_error"] is not None
    err_formatted = format_metadata_preflight_report(err_report)
    assert "GitHub Issues status**: unknown" in err_formatted
