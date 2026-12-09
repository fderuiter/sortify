"""Unit tests for scripts/_github_app_auth.py."""

from __future__ import annotations

import base64
import json
from unittest.mock import MagicMock, patch

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from scripts._github_app_auth import (
    _b64url_encode,
    create_github_app_jwt,
    mint_github_app_installation_token,
    resolve_github_app_token,
)


def _generate_rsa_pem() -> tuple[rsa.RSAPrivateKey, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    return key, pem


def _b64_decode(seg: str) -> bytes:
    pad = "=" * (-len(seg) % 4)
    return base64.urlsafe_b64decode(seg + pad)


def test_b64url_encode_strips_padding():
    assert _b64url_encode(b"a") == "YQ"
    assert "=" not in _b64url_encode(b"hello world")


def test_create_github_app_jwt_positional_and_keyword_now():
    key, pem = _generate_rsa_pem()

    jwt_pos = create_github_app_jwt(" 12345 ", pem, 1_700_000_000)
    jwt_kw = create_github_app_jwt("12345", pem.replace("\n", "\\n"), now=1_700_000_000)
    assert jwt_pos == jwt_kw

    parts = jwt_pos.split(".")
    assert len(parts) == 3
    assert json.loads(_b64_decode(parts[0])) == {"alg": "RS256", "typ": "JWT"}
    assert json.loads(_b64_decode(parts[1])) == {
        "iat": 1_699_999_940,
        "exp": 1_700_000_540,
        "iss": "12345",
    }
    key.public_key().verify(
        _b64_decode(parts[2]),
        f"{parts[0]}.{parts[1]}".encode("ascii"),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_create_github_app_jwt_rejects_invalid_inputs():
    _, pem = _generate_rsa_pem()
    with pytest.raises(ValueError, match="App ID must not be empty"):
        create_github_app_jwt("   ", pem)

    with pytest.raises(ValueError, match="private key must not be empty"):
        create_github_app_jwt("12345", "   ")

    ec_key = ec.generate_private_key(ec.SECP256R1())
    ec_pem = ec_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    with pytest.raises(ValueError, match="RSA private key"):
        create_github_app_jwt("12345", ec_pem)


def test_mint_github_app_installation_token_with_permissions_and_masking(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    _, pem = _generate_rsa_pem()
    session = MagicMock()
    session.get.return_value = MagicMock(status_code=200, json=lambda: {"id": 999})
    session.post.return_value = MagicMock(
        status_code=201, json=lambda: {"token": "ghs_test_scoped_token"}
    )
    monkeypatch.setenv("GITHUB_ACTIONS", "true")

    token = mint_github_app_installation_token(
        "12345",
        pem,
        "fderuiter",
        "sortify",
        permissions={"administration": "write"},
        session=session,
    )
    assert token == "ghs_test_scoped_token"
    assert session.post.call_args.kwargs["json"] == {
        "repositories": ["sortify"],
        "permissions": {"administration": "write"},
    }
    captured = capsys.readouterr()
    assert "::add-mask::ghs_test_scoped_token" in captured.out


def test_mint_github_app_installation_token_defaults_to_requests_with_permissions(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    _, pem = _generate_rsa_pem()
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)

    with (
        patch("scripts._github_app_auth.requests.get") as mock_get,
        patch("scripts._github_app_auth.requests.post") as mock_post,
    ):
        mock_get.return_value = MagicMock(status_code=200, json=lambda: {"id": 555})
        mock_post.return_value = MagicMock(
            status_code=200, json=lambda: {"token": "ghs_test_default_token"}
        )
        token = mint_github_app_installation_token(
            "12345",
            pem,
            "fderuiter",
            "sortify",
            permissions={"issues": "write"},
        )

    assert token == "ghs_test_default_token"
    assert mock_post.call_args.kwargs["json"] == {
        "repositories": ["sortify"],
        "permissions": {"issues": "write"},
    }
    assert "::add-mask::" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "bad_permissions",
    [
        None,
        {},
        {"": "write"},
        {"issues": "  "},
    ],
)
def test_mint_github_app_installation_token_rejects_missing_or_empty_permissions(
    bad_permissions: dict[str, str] | None,
):
    _, pem = _generate_rsa_pem()
    session = MagicMock()

    with pytest.raises(ValueError, match="permissions"):
        mint_github_app_installation_token(
            "12345",
            pem,
            "fderuiter",
            "sortify",
            permissions=bad_permissions,
            session=session,
        )

    session.get.assert_not_called()
    session.post.assert_not_called()


def test_mint_github_app_installation_token_error_paths():
    _, pem = _generate_rsa_pem()
    perms = {"issues": "write"}

    bad_install = MagicMock()
    bad_install.get.return_value = MagicMock(status_code=404)
    with pytest.raises(RuntimeError, match="Failed to look up GitHub App installation"):
        mint_github_app_installation_token(
            "123", pem, "fderuiter", "sortify", permissions=perms, session=bad_install
        )

    missing_id = MagicMock()
    missing_id.get.return_value = MagicMock(status_code=200, json=lambda: {})
    with pytest.raises(RuntimeError, match="missing 'id'"):
        mint_github_app_installation_token(
            "123", pem, "fderuiter", "sortify", permissions=perms, session=missing_id
        )

    bad_mint = MagicMock()
    bad_mint.get.return_value = MagicMock(status_code=200, json=lambda: {"id": 42})
    bad_mint.post.return_value = MagicMock(status_code=403)
    with pytest.raises(RuntimeError, match="Failed to mint GitHub App installation"):
        mint_github_app_installation_token(
            "123", pem, "fderuiter", "sortify", permissions=perms, session=bad_mint
        )

    missing_tok = MagicMock()
    missing_tok.get.return_value = MagicMock(status_code=200, json=lambda: {"id": 42})
    missing_tok.post.return_value = MagicMock(status_code=201, json=lambda: {})
    with pytest.raises(RuntimeError, match="did not include a token"):
        mint_github_app_installation_token(
            "123", pem, "fderuiter", "sortify", permissions=perms, session=missing_tok
        )


def test_resolve_github_app_token_contracts():
    _, pem = _generate_rsa_pem()
    session = MagicMock()
    session.get.return_value = MagicMock(status_code=200, json=lambda: {"id": 77})
    session.post.return_value = MagicMock(
        status_code=201, json=lambda: {"token": "ghs_resolved_tok"}
    )

    assert (
        resolve_github_app_token(
            "fderuiter",
            "sortify",
            app_id="123",
            app_private_key=pem,
            permissions={"contents": "write", "pull_requests": "write"},
            session=session,
        )
        == "ghs_resolved_tok"
    )
    assert session.post.call_args.kwargs["json"] == {
        "repositories": ["sortify"],
        "permissions": {"contents": "write", "pull_requests": "write"},
    }

    for bad_permissions in (None, {}):
        strict_session = MagicMock()
        with pytest.raises(ValueError, match="permissions"):
            resolve_github_app_token(
                "fderuiter",
                "sortify",
                app_id="123",
                app_private_key=pem,
                permissions=bad_permissions,
                session=strict_session,
                error_cls=RuntimeError,
            )
        strict_session.get.assert_not_called()
        strict_session.post.assert_not_called()

    assert (
        resolve_github_app_token(
            "fderuiter",
            "sortify",
            fallback_token="  ghp_fallback  ",
        )
        == "ghp_fallback"
    )

    with pytest.raises(ValueError, match="APP_A and KEY_A must be provided together"):
        resolve_github_app_token(
            "fderuiter",
            "sortify",
            app_id="123",
            app_private_key="",
            app_id_env="APP_A",
            app_private_key_env="KEY_A",
            error_cls=ValueError,
        )

    with pytest.raises(RuntimeError, match="custom required msg"):
        resolve_github_app_token(
            "fderuiter",
            "sortify",
            fallback_token="ghp_fallback",
            require_app_token=True,
            missing_required_message="custom required msg",
            error_cls=RuntimeError,
        )

    with pytest.raises(RuntimeError, match="custom missing msg"):
        resolve_github_app_token(
            "fderuiter",
            "sortify",
            missing_any_message="custom missing msg",
            error_cls=RuntimeError,
        )
