"""Shared GitHub App RS256 JWT signing, installation token minting, and credential resolution."""

from __future__ import annotations

import base64
import json
import os
import time
from typing import Any

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

GITHUB_API_VERSION = "2022-11-28"


def _b64url_encode(data: bytes) -> str:
    """Encode bytes as unpadded URL-safe Base64 for JWT segments."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def create_github_app_jwt(
    app_id: str,
    private_key_pem: str,
    now: int | None = None,
) -> str:
    """Create a short-lived RS256 JWT for authenticating as a GitHub App."""
    app_id_clean = str(app_id).strip()
    if not app_id_clean:
        raise ValueError("GitHub App ID must not be empty.")

    pem_clean = private_key_pem.strip()
    if "\\n" in pem_clean and "\n" not in pem_clean:
        pem_clean = pem_clean.replace("\\n", "\n")
    if not pem_clean:
        raise ValueError("GitHub App private key must not be empty.")

    private_key = serialization.load_pem_private_key(
        pem_clean.encode("utf-8"), password=None
    )
    if not isinstance(private_key, rsa.RSAPrivateKey):
        raise ValueError("GitHub App private key must be an RSA private key.")

    ts = int(time.time()) if now is None else int(now)
    header = {"alg": "RS256", "typ": "JWT"}
    payload = {
        "iat": ts - 60,
        "exp": ts + 540,
        "iss": app_id_clean,
    }
    header_b64 = _b64url_encode(
        json.dumps(header, separators=(",", ":")).encode("utf-8")
    )
    payload_b64 = _b64url_encode(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    )
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header_b64}.{payload_b64}.{_b64url_encode(signature)}"


def _validate_app_permissions(permissions: dict[str, str] | None) -> dict[str, str]:
    """Validate that explicit, non-empty GitHub App token permissions are provided."""
    if not isinstance(permissions, dict) or not permissions:
        raise ValueError(
            "GitHub App installation tokens require a non-empty 'permissions' mapping."
        )
    cleaned: dict[str, str] = {}
    for scope, level in permissions.items():
        if (
            not isinstance(scope, str)
            or not scope.strip()
            or not isinstance(level, str)
            or not level.strip()
        ):
            raise ValueError(
                "GitHub App 'permissions' must map non-empty permission names to non-empty access levels."
            )
        cleaned[scope.strip()] = level.strip()
    return cleaned


def mint_github_app_installation_token(
    app_id: str,
    private_key_pem: str,
    owner: str,
    repo: str,
    *,
    permissions: dict[str, str] | None = None,
    session: Any | None = None,
    api_version: str = GITHUB_API_VERSION,
) -> str:
    """Mint a short-lived GitHub App installation token scoped to owner/repo and explicit permissions."""
    validated_permissions = _validate_app_permissions(permissions)
    jwt_token = create_github_app_jwt(app_id, private_key_pem)
    jwt_headers = {
        "Authorization": f"Bearer {jwt_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": api_version,
    }
    http = session if session is not None else requests

    install_url = f"https://api.github.com/repos/{owner}/{repo}/installation"
    install_resp = http.get(install_url, headers=jwt_headers, timeout=30)
    if install_resp.status_code != 200:
        raise RuntimeError(
            f"Failed to look up GitHub App installation for {owner}/{repo}: "
            f"HTTP {install_resp.status_code}"
        )
    install_data = install_resp.json()
    installation_id = install_data.get("id") if isinstance(install_data, dict) else None
    if not installation_id:
        raise RuntimeError(
            f"GitHub App installation response missing 'id' for {owner}/{repo}."
        )

    token_url = (
        f"https://api.github.com/app/installations/{installation_id}/access_tokens"
    )
    token_payload: dict[str, Any] = {
        "repositories": [repo],
        "permissions": validated_permissions,
    }

    token_resp = http.post(
        token_url,
        headers=jwt_headers,
        json=token_payload,
        timeout=30,
    )
    if token_resp.status_code not in (200, 201):
        raise RuntimeError(
            f"Failed to mint GitHub App installation token for {owner}/{repo}: "
            f"HTTP {token_resp.status_code}"
        )
    token_data = token_resp.json()
    minted_token = token_data.get("token") if isinstance(token_data, dict) else None
    if not minted_token or not isinstance(minted_token, str):
        raise RuntimeError("GitHub App access_tokens response did not include a token.")

    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{minted_token}", flush=True)

    return minted_token


def resolve_github_app_token(
    owner: str,
    repo: str,
    *,
    app_id: str | None = None,
    app_private_key: str | None = None,
    fallback_token: str | None = None,
    require_app_token: bool = False,
    permissions: dict[str, str] | None = None,
    session: Any | None = None,
    app_id_env: str = "GITHUB_APP_ID",
    app_private_key_env: str = "GITHUB_APP_PRIVATE_KEY",
    missing_required_message: str | None = None,
    missing_any_message: str | None = None,
    error_cls: type[Exception] = ValueError,
) -> str:
    """Resolve a GitHub authentication token, preferring a scoped GitHub App installation token."""
    app_id_clean = (app_id or "").strip()
    app_key_clean = (app_private_key or "").strip()

    if bool(app_id_clean) != bool(app_key_clean):
        raise error_cls(
            f"Both {app_id_env} and {app_private_key_env} must be provided together."
        )

    if app_id_clean and app_key_clean:
        validated_permissions = _validate_app_permissions(permissions)
        return mint_github_app_installation_token(
            app_id_clean,
            app_key_clean,
            owner,
            repo,
            permissions=validated_permissions,
            session=session,
        )

    if require_app_token:
        raise error_cls(
            missing_required_message
            or f"{app_id_env} and {app_private_key_env} are required."
        )

    if fallback_token and fallback_token.strip():
        return fallback_token.strip()

    raise error_cls(
        missing_any_message
        or "No GitHub App credentials or GITHUB_TOKEN/GH_TOKEN available."
    )
