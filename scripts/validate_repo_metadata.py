"""Validate, sync, and audit GitHub repository metadata and custom social preview status.

Supports four complementary modes:
1. Offline canonical manifest check (`--check`, default): validates
   `.github/repository-metadata.json` schema, description length/non-placeholder rules,
   HTTPS homepage URL, GitHub topic syntax and limits, and the tracked social preview PNG
   dimensions (`1280x640`).
2. Idempotent API reconciliation (`--apply`, with optional `--dry-run` and
   `--require-app-token`): validates the manifest, enforces `refs/heads/main` when
   mutating GitHub, reconciles `description` and `homepage` via
   `PATCH /repos/{owner}/{repo}` and `topics` via `PUT /repos/{owner}/{repo}/topics`
   using a short-lived GitHub App token scoped to `administration: write`, and verifies
   the updated API-managed fields.
3. Live drift audit (`--live`): compares live GitHub `description`, `homepage`, and
   `topics` against `.github/repository-metadata.json` and verifies a custom OpenGraph
   social preview image is configured (via GraphQL `repository.usesCustomOpenGraphImage`
   with HTML `og:image` fallback).
4. Repository metadata preflight (`--preflight`): reports live description, homepage,
   topic drift, custom OpenGraph status, `has_issues` status, and exact admin recovery
   steps (exiting 0 when live metadata and custom social preview match the manifest).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import struct
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts._github_app_auth import (  # noqa: E402
    GITHUB_API_VERSION,
    resolve_github_app_token,
)

DEFAULT_METADATA_PATH = REPO_ROOT / ".github" / "repository-metadata.json"
DEFAULT_REPOSITORY = "fderuiter/sortify"
MAIN_REF = "refs/heads/main"
METADATA_SYNC_APP_ID_ENV = "METADATA_SYNC_APP_ID"
METADATA_SYNC_APP_PRIVATE_KEY_ENV = "METADATA_SYNC_APP_PRIVATE_KEY"
FALLBACK_APP_ID_ENV = "RULESET_SYNC_APP_ID"
FALLBACK_APP_PRIVATE_KEY_ENV = "RULESET_SYNC_APP_PRIVATE_KEY"

MAX_DESCRIPTION_LENGTH = 350
MAX_TOPICS_COUNT = 20
MAX_TOPIC_LENGTH = 50
TOPIC_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,48}[a-z0-9])?$")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
DEFAULT_OG_IMAGE_HOST = "opengraph.githubassets.com"
PLACEHOLDER_DESCRIPTIONS = frozenset(
    {
        "auto-file-sorting program of sorts.",
        "auto-file-sorting program of sorts",
        "todo",
        "tbd",
        "placeholder",
    }
)
GRAPHQL_OG_QUERY = """
query ($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    usesCustomOpenGraphImage
    openGraphImageUrl
  }
}
""".strip()


class _OgImageParser(HTMLParser):
    """Extract the `og:image` meta tag content from a GitHub repository HTML page."""

    def __init__(self) -> None:
        super().__init__()
        self.og_image_url: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.og_image_url is not None or tag.lower() != "meta":
            return
        attr_map = {
            key.lower(): (value or "").strip()
            for key, value in attrs
            if key is not None
        }
        if attr_map.get("property") == "og:image" or attr_map.get("name") == "og:image":
            content = attr_map.get("content", "")
            if content:
                self.og_image_url = content


def split_repository_slug(repo: str) -> tuple[str, str]:
    """Parse an 'owner/repo' string into its two non-empty components."""
    segments = [segment.strip() for segment in repo.split("/") if segment.strip()]
    if len(segments) != 2:
        raise ValueError(
            f"Invalid repository slug {repo!r}; expected 'owner/repo' format."
        )
    return segments[0], segments[1]


def build_github_api_headers(token: str | None) -> dict[str, str]:
    """Build standard GitHub REST/GraphQL headers with optional Bearer auth."""
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
    }
    if token and token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"
    return headers


def read_png_dimensions(png_path: Path) -> tuple[int, int]:
    """Read width and height from a PNG file's IHDR header without external decoders."""
    header = png_path.read_bytes()[:24]
    if len(header) < 24 or header[:8] != PNG_SIGNATURE:
        raise ValueError(f"{png_path} is not a valid PNG file (bad signature).")
    chunk_length, chunk_type = struct.unpack(">I4s", header[8:16])
    if chunk_type != b"IHDR" or chunk_length < 8:
        raise ValueError(f"{png_path} is missing a valid PNG IHDR chunk.")
    width, height = struct.unpack(">II", header[16:24])
    return width, height


def validate_metadata_payload(
    payload: Any,
    *,
    repo_root: Path = REPO_ROOT,
    source_label: str = ".github/repository-metadata.json",
    check_asset_file: bool = True,
) -> list[str]:
    """Validate repository metadata manifest schema, GitHub limits, and social preview asset."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return [
            f"{source_label}: expected top-level JSON object, got {type(payload).__name__}"
        ]

    description = payload.get("description")
    if not isinstance(description, str) or not description.strip():
        errors.append(f"{source_label}: 'description' must be a non-empty string")
    else:
        clean_desc = description.strip()
        if "\n" in clean_desc or "\r" in clean_desc:
            errors.append(f"{source_label}: 'description' must be a single line")
        if len(clean_desc) > MAX_DESCRIPTION_LENGTH:
            errors.append(
                f"{source_label}: 'description' length {len(clean_desc)} exceeds "
                f"GitHub limit of {MAX_DESCRIPTION_LENGTH} characters"
            )
        if clean_desc.lower() in PLACEHOLDER_DESCRIPTIONS:
            errors.append(
                f"{source_label}: 'description' must not use placeholder text ({clean_desc!r})"
            )

    homepage = payload.get("homepage")
    if not isinstance(homepage, str) or not homepage.strip():
        errors.append(f"{source_label}: 'homepage' must be a non-empty HTTPS URL")
    else:
        parsed_hp = urlparse(homepage.strip())
        if parsed_hp.scheme != "https" or not parsed_hp.netloc:
            errors.append(
                f"{source_label}: 'homepage' must be a valid https:// URL, got {homepage!r}"
            )

    topics = payload.get("topics")
    if not isinstance(topics, list) or not topics:
        errors.append(f"{source_label}: 'topics' must be a non-empty list of strings")
    else:
        if len(topics) > MAX_TOPICS_COUNT:
            errors.append(
                f"{source_label}: 'topics' has {len(topics)} entries, exceeding "
                f"GitHub limit of {MAX_TOPICS_COUNT}"
            )
        seen_topics: set[str] = set()
        for idx, topic in enumerate(topics):
            if not isinstance(topic, str) or not topic:
                errors.append(
                    f"{source_label}: topics[{idx}] must be a non-empty string"
                )
                continue
            if len(topic) > MAX_TOPIC_LENGTH or not TOPIC_PATTERN.match(topic):
                errors.append(
                    f"{source_label}: topics[{idx}] ({topic!r}) must be lowercase "
                    f"alphanumeric/hyphenated and at most {MAX_TOPIC_LENGTH} characters"
                )
            if topic in seen_topics:
                errors.append(f"{source_label}: duplicate topic {topic!r}")
            seen_topics.add(topic)

    social = payload.get("social_preview")
    if not isinstance(social, dict):
        errors.append(f"{source_label}: 'social_preview' must be an object")
    else:
        rel_path = social.get("path")
        expected_w = social.get("width")
        expected_h = social.get("height")
        if not isinstance(rel_path, str) or not rel_path.strip():
            errors.append(
                f"{source_label}: social_preview.path must be a non-empty relative path"
            )
            rel_path = None
        if (
            not isinstance(expected_w, int)
            or isinstance(expected_w, bool)
            or expected_w <= 0
        ):
            errors.append(
                f"{source_label}: social_preview.width must be a positive integer"
            )
            expected_w = None
        if (
            not isinstance(expected_h, int)
            or isinstance(expected_h, bool)
            or expected_h <= 0
        ):
            errors.append(
                f"{source_label}: social_preview.height must be a positive integer"
            )
            expected_h = None

        if check_asset_file and rel_path is not None:
            candidate = Path(rel_path)
            if candidate.is_absolute():
                errors.append(
                    f"{source_label}: social_preview.path must be repository-relative, got {rel_path!r}"
                )
            else:
                resolved_root = repo_root.resolve()
                resolved_asset = (resolved_root / candidate).resolve()
                if not resolved_asset.is_relative_to(resolved_root):
                    errors.append(
                        f"{source_label}: social_preview.path escapes repository root ({rel_path!r})"
                    )
                elif not resolved_asset.is_file():
                    errors.append(
                        f"{source_label}: social preview asset not found at {rel_path!r}"
                    )
                else:
                    try:
                        actual_w, actual_h = read_png_dimensions(resolved_asset)
                    except (OSError, ValueError) as exc:
                        errors.append(
                            f"{source_label}: failed to inspect social preview PNG ({exc})"
                        )
                    else:
                        if (
                            expected_w is not None
                            and expected_h is not None
                            and (actual_w, actual_h) != (expected_w, expected_h)
                        ):
                            errors.append(
                                f"{source_label}: social preview {rel_path!r} is "
                                f"{actual_w}x{actual_h}, expected {expected_w}x{expected_h}"
                            )

    return errors


def load_metadata_file(
    metadata_path: Path = DEFAULT_METADATA_PATH,
    *,
    repo_root: Path = REPO_ROOT,
    check_asset_file: bool = True,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Load and validate a tracked repository metadata JSON manifest."""
    try:
        raw_text = metadata_path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, [f"{metadata_path}: failed to read metadata file ({exc})"]

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return None, [f"{metadata_path}: invalid JSON ({exc})"]

    errors = validate_metadata_payload(
        payload,
        repo_root=repo_root,
        source_label=str(metadata_path),
        check_asset_file=check_asset_file,
    )
    if errors or not isinstance(payload, dict):
        return None, errors
    return payload, []


def resolve_metadata_apply_token(
    repo: str,
    *,
    token: str | None = None,
    app_id: str | None = None,
    app_private_key: str | None = None,
    require_app_token: bool = False,
    session: Any | None = None,
) -> str:
    """Resolve a GitHub token for --apply, preferring a scoped GitHub App token."""
    owner, repo_name = split_repository_slug(repo)
    return resolve_github_app_token(
        owner,
        repo_name,
        app_id=app_id,
        app_private_key=app_private_key,
        fallback_token=token,
        require_app_token=require_app_token,
        permissions={"administration": "write"},
        session=session if session is not None else requests,
        app_id_env=METADATA_SYNC_APP_ID_ENV,
        app_private_key_env=METADATA_SYNC_APP_PRIVATE_KEY_ENV,
        missing_required_message=(
            f"{METADATA_SYNC_APP_ID_ENV}/{METADATA_SYNC_APP_PRIVATE_KEY_ENV} "
            f"(or {FALLBACK_APP_ID_ENV}/{FALLBACK_APP_PRIVATE_KEY_ENV}) "
            "are required when --require-app-token is set."
        ),
        missing_any_message=(
            "No GitHub App credentials or GITHUB_TOKEN/GH_TOKEN available for --apply."
        ),
        error_cls=ValueError,
    )


def fetch_live_repository_metadata(
    repo: str,
    token: str | None,
    *,
    session: Any | None = None,
) -> dict[str, Any]:
    """Fetch live repository metadata (description, homepage, topics) via REST API."""
    owner, repo_name = split_repository_slug(repo)
    url = f"https://api.github.com/repos/{owner}/{repo_name}"
    http = session if session is not None else requests
    resp = http.get(url, headers=build_github_api_headers(token), timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if not isinstance(data, dict):
        raise ValueError("Unexpected response from GitHub repository endpoint.")
    return data


def inspect_custom_opengraph_status(
    repo: str,
    token: str | None,
    *,
    session: Any | None = None,
) -> tuple[bool, str]:
    """Return `(uses_custom_image, detail)` via GraphQL when authenticated or HTML og:image fallback."""
    owner, repo_name = split_repository_slug(repo)
    http = session if session is not None else requests

    if token and token.strip():
        gql_resp = http.post(
            "https://api.github.com/graphql",
            headers=build_github_api_headers(token),
            json={
                "query": GRAPHQL_OG_QUERY,
                "variables": {"owner": owner, "name": repo_name},
            },
            timeout=30,
        )
        if gql_resp.status_code == 200:
            body = gql_resp.json()
            if isinstance(body, dict) and not body.get("errors"):
                repo_node = (body.get("data") or {}).get("repository")
                if (
                    isinstance(repo_node, dict)
                    and "usesCustomOpenGraphImage" in repo_node
                ):
                    uses_custom = bool(repo_node["usesCustomOpenGraphImage"])
                    og_url = str(repo_node.get("openGraphImageUrl") or "")
                    if uses_custom and DEFAULT_OG_IMAGE_HOST not in og_url:
                        return True, og_url or "custom OpenGraph image enabled"
                    return False, og_url or "usesCustomOpenGraphImage=false"

    page_resp = http.get(
        f"https://github.com/{owner}/{repo_name}",
        headers={"User-Agent": "sortify-metadata-audit/1.0"},
        timeout=30,
    )
    page_resp.raise_for_status()
    parser = _OgImageParser()
    parser.feed(page_resp.text)
    og_url = parser.og_image_url
    if not og_url:
        raise ValueError(
            f"Could not locate og:image meta tag on https://github.com/{owner}/{repo_name}."
        )
    if DEFAULT_OG_IMAGE_HOST in og_url:
        return False, og_url
    return True, og_url


def build_planned_payloads(manifest: dict[str, Any]) -> dict[str, Any]:
    """Build the REST payloads for PATCH /repos/{owner}/{repo} and PUT .../topics."""
    return {
        "patch_repo": {
            "description": manifest["description"].strip(),
            "homepage": manifest["homepage"].strip(),
        },
        "put_topics": {
            "names": list(manifest["topics"]),
        },
    }


def audit_live_metadata(
    repo: str,
    token: str | None,
    *,
    metadata_path: Path = DEFAULT_METADATA_PATH,
    repo_root: Path = REPO_ROOT,
    check_social_preview: bool = True,
    session: Any | None = None,
) -> list[str]:
    """Compare live GitHub repository metadata and OpenGraph status against the manifest."""
    manifest, validation_errors = load_metadata_file(
        metadata_path, repo_root=repo_root, check_asset_file=True
    )
    if validation_errors or manifest is None:
        return validation_errors

    try:
        live_repo = fetch_live_repository_metadata(repo, token, session=session)
    except (OSError, ValueError, requests.RequestException) as exc:
        return [
            f"live metadata audit ({repo}): failed to query GitHub repository API ({exc})"
        ]

    errors: list[str] = []
    expected_desc = manifest["description"].strip()
    live_desc = str(live_repo.get("description") or "").strip()
    if live_desc != expected_desc:
        errors.append(
            f"live metadata audit ({repo}): description drift — "
            f"live={live_desc!r}, expected={expected_desc!r}"
        )

    expected_hp = manifest["homepage"].strip()
    live_hp = str(live_repo.get("homepage") or "").strip()
    if live_hp != expected_hp:
        errors.append(
            f"live metadata audit ({repo}): homepage drift — "
            f"live={live_hp!r}, expected={expected_hp!r}"
        )

    expected_topics = sorted(manifest["topics"])
    raw_live_topics = live_repo.get("topics")
    live_topics = (
        sorted(str(t) for t in raw_live_topics if isinstance(t, str))
        if isinstance(raw_live_topics, list)
        else []
    )
    if live_topics != expected_topics:
        missing = sorted(set(expected_topics) - set(live_topics))
        extra = sorted(set(live_topics) - set(expected_topics))
        errors.append(
            f"live metadata audit ({repo}): topics drift — "
            f"missing={missing}, extra={extra}"
        )

    if check_social_preview:
        social = manifest["social_preview"]
        try:
            uses_custom, detail = inspect_custom_opengraph_status(
                repo, token, session=session
            )
        except (OSError, ValueError, requests.RequestException) as exc:
            errors.append(
                f"live metadata audit ({repo}): failed to verify custom social preview ({exc})"
            )
        else:
            if not uses_custom:
                errors.append(
                    f"live metadata audit ({repo}): repository is serving GitHub's default "
                    f"OpenGraph image ({detail}); upload {social['path']!r} "
                    f"({social['width']}x{social['height']}) in GitHub "
                    "Settings > General > Social preview."
                )

    return errors


def build_metadata_recovery_steps(
    repo: str = DEFAULT_REPOSITORY,
    *,
    manifest: dict[str, Any] | None = None,
    include_api_sync: bool = True,
    include_social_preview: bool = True,
) -> list[str]:
    """Return exact repository-admin recovery steps to reconcile metadata and social preview."""
    social = (manifest or {}).get("social_preview")
    asset_path = (
        social.get("path", "docs/assets/social-preview.png")
        if isinstance(social, dict)
        else "docs/assets/social-preview.png"
    )
    asset_w = social.get("width", 1280) if isinstance(social, dict) else 1280
    asset_h = social.get("height", 640) if isinstance(social, dict) else 640

    steps: list[str] = []
    if include_api_sync:
        steps.append(
            f"Create or install a GitHub App on `{repo}` with Repository permission "
            "`Administration: Read and write`, then configure repository secrets "
            f"`{METADATA_SYNC_APP_ID_ENV}` and `{METADATA_SYNC_APP_PRIVATE_KEY_ENV}` "
            f"(or reuse `{FALLBACK_APP_ID_ENV}` and `{FALLBACK_APP_PRIVATE_KEY_ENV}`)."
        )
        steps.append(
            "Trigger **Nightly Maintenance** (`.github/workflows/maintenance.yml`) via "
            "`workflow_dispatch` on `refs/heads/main` with `task=metadata-sync` "
            '(or apply locally with `uv run python scripts/validate_repo_metadata.py --apply --token "$REPO_ADMIN_TOKEN"`).'
        )
    if include_social_preview:
        steps.append(
            "GitHub provides no public API to upload social preview images: open "
            "**Settings > General > Social preview > Edit > Upload an image...** and upload "
            f"`{asset_path}` (`{asset_w}x{asset_h}`)."
        )
    steps.append(
        "Verify live compliance with "
        "`uv run python scripts/validate_repo_metadata.py --preflight` and "
        "`uv run python scripts/validate_repo_metadata.py --live`."
    )
    return steps


def preflight_repository_metadata(
    repo: str,
    token: str | None,
    *,
    metadata_path: Path = DEFAULT_METADATA_PATH,
    repo_root: Path = REPO_ROOT,
    session: Any | None = None,
) -> dict[str, Any]:
    """Inspect live metadata, topic drift, custom OpenGraph status, and `has_issues` with recovery steps."""
    manifest, manifest_errors = load_metadata_file(
        metadata_path, repo_root=repo_root, check_asset_file=True
    )
    errors: list[str] = list(manifest_errors)

    live_repo: dict[str, Any] | None = None
    has_issues: bool | None = None
    api_error: str | None = None
    try:
        live_repo = fetch_live_repository_metadata(repo, token, session=session)
        if "has_issues" in live_repo:
            has_issues = bool(live_repo["has_issues"])
    except (OSError, ValueError, requests.RequestException) as exc:
        api_error = f"metadata preflight ({repo}): failed to query GitHub repository API ({exc})"
        errors.append(api_error)

    expected_desc = manifest["description"].strip() if manifest is not None else ""
    expected_hp = manifest["homepage"].strip() if manifest is not None else ""
    expected_topics = sorted(manifest["topics"]) if manifest is not None else []

    live_desc: str | None = None
    live_hp: str | None = None
    live_topics: list[str] = []
    missing_topics: list[str] = []
    extra_topics: list[str] = []
    description_ok = False
    homepage_ok = False
    topics_ok = False

    if manifest is not None and live_repo is not None:
        live_desc = str(live_repo.get("description") or "").strip()
        description_ok = live_desc == expected_desc
        if not description_ok:
            errors.append(
                f"metadata preflight ({repo}): description drift — "
                f"live={live_desc!r}, expected={expected_desc!r}"
            )

        live_hp = str(live_repo.get("homepage") or "").strip()
        homepage_ok = live_hp == expected_hp
        if not homepage_ok:
            errors.append(
                f"metadata preflight ({repo}): homepage drift — "
                f"live={live_hp!r}, expected={expected_hp!r}"
            )

        raw_live_topics = live_repo.get("topics")
        live_topics = (
            sorted(str(t) for t in raw_live_topics if isinstance(t, str))
            if isinstance(raw_live_topics, list)
            else []
        )
        missing_topics = sorted(set(expected_topics) - set(live_topics))
        extra_topics = sorted(set(live_topics) - set(expected_topics))
        topics_ok = not missing_topics and not extra_topics
        if not topics_ok:
            errors.append(
                f"metadata preflight ({repo}): topics drift — "
                f"missing={missing_topics}, extra={extra_topics}"
            )

    custom_opengraph_ok = False
    opengraph_detail = ""
    opengraph_error: str | None = None
    try:
        custom_opengraph_ok, opengraph_detail = inspect_custom_opengraph_status(
            repo, token, session=session
        )
    except (OSError, ValueError, requests.RequestException) as exc:
        opengraph_error = f"metadata preflight ({repo}): failed to verify custom social preview ({exc})"
        errors.append(opengraph_error)
    else:
        if not custom_opengraph_ok:
            social = manifest["social_preview"] if manifest is not None else {}
            asset_path = social.get("path", "docs/assets/social-preview.png")
            asset_w = social.get("width", 1280)
            asset_h = social.get("height", 640)
            errors.append(
                f"metadata preflight ({repo}): repository is serving GitHub's default "
                f"OpenGraph image ({opengraph_detail}); upload {asset_path!r} "
                f"({asset_w}x{asset_h}) in GitHub Settings > General > Social preview."
            )

    live_metadata_ok = len(errors) == 0
    needs_api_sync = not (description_ok and homepage_ok and topics_ok)
    needs_social_preview = not custom_opengraph_ok
    recovery_steps = (
        []
        if live_metadata_ok
        else build_metadata_recovery_steps(
            repo,
            manifest=manifest,
            include_api_sync=needs_api_sync,
            include_social_preview=needs_social_preview,
        )
    )
    return {
        "repo": repo,
        "has_issues": has_issues,
        "api_error": api_error,
        "live_metadata_ok": live_metadata_ok,
        "description_ok": description_ok,
        "live_description": live_desc,
        "expected_description": expected_desc,
        "homepage_ok": homepage_ok,
        "live_homepage": live_hp,
        "expected_homepage": expected_hp,
        "topics_ok": topics_ok,
        "live_topics": live_topics,
        "expected_topics": expected_topics,
        "missing_topics": missing_topics,
        "extra_topics": extra_topics,
        "custom_opengraph_ok": custom_opengraph_ok,
        "opengraph_detail": opengraph_detail,
        "opengraph_error": opengraph_error,
        "errors": errors,
        "recovery_steps": recovery_steps,
    }


def format_metadata_preflight_report(report: dict[str, Any]) -> str:
    """Format a repository-metadata preflight report as readable markdown."""
    repo = str(report.get("repo", DEFAULT_REPOSITORY))
    live_ok = bool(report.get("live_metadata_ok"))
    has_issues = report.get("has_issues")
    api_error = report.get("api_error")
    errors = report.get("errors") or []
    recovery_steps = report.get("recovery_steps") or []

    if has_issues is True:
        issues_status = "enabled (`has_issues: true`)"
    elif has_issues is False:
        issues_status = (
            "disabled (`has_issues: false` — workflows will use `GITHUB_STEP_SUMMARY`, "
            "annotations, and retained triage artifacts)"
        )
    else:
        issues_status = f"unknown ({api_error or 'not reported'})"

    if api_error:
        desc_status = f"unknown ({api_error})"
        hp_status = f"unknown ({api_error})"
        topics_status = f"unknown ({api_error})"
    else:
        desc_status = (
            f"matches (`{report.get('live_description')}`)"
            if report.get("description_ok")
            else f"drifted (live={report.get('live_description')!r}, expected={report.get('expected_description')!r})"
        )
        hp_status = (
            f"matches (`{report.get('live_homepage')}`)"
            if report.get("homepage_ok")
            else f"drifted (live={report.get('live_homepage')!r}, expected={report.get('expected_homepage')!r})"
        )
        if report.get("topics_ok"):
            live_topics = report.get("live_topics") or []
            topics_status = f"matches ({len(live_topics)} topics)"
        else:
            topics_status = (
                f"drifted (missing={report.get('missing_topics') or []}, "
                f"extra={report.get('extra_topics') or []})"
            )

    if report.get("opengraph_error"):
        og_status = f"unknown ({report['opengraph_error']})"
    elif report.get("custom_opengraph_ok"):
        og_status = f"custom image configured ({report.get('opengraph_detail')})"
    else:
        og_status = f"default GitHub card ({report.get('opengraph_detail') or DEFAULT_OG_IMAGE_HOST})"

    overall_status = (
        "compliant (live metadata and custom OpenGraph image match `.github/repository-metadata.json`)"
        if live_ok
        else "drifted or incomplete"
    )
    lines = [
        f"## Repository Metadata Preflight (`{repo}`)",
        "",
        f"- **Live metadata status**: {overall_status}",
        f"- **Description**: {desc_status}",
        f"- **Homepage**: {hp_status}",
        f"- **Topics**: {topics_status}",
        f"- **Custom OpenGraph image**: {og_status}",
        f"- **GitHub Issues status**: {issues_status}",
    ]
    if errors:
        lines.extend(["", "### Live Metadata Drift Details"])
        for err in errors:
            lines.append(f"- {err}")
    if recovery_steps:
        lines.extend(["", "### Admin Recovery Steps (`metadata-sync`)"])
        for idx, step in enumerate(recovery_steps, start=1):
            lines.append(f"{idx}. {step}")
    return "\n".join(lines)


def apply_metadata(
    repo: str,
    token: str | None = None,
    *,
    metadata_path: Path = DEFAULT_METADATA_PATH,
    repo_root: Path = REPO_ROOT,
    dry_run: bool = False,
    app_id: str | None = None,
    app_private_key: str | None = None,
    require_app_token: bool = False,
    github_ref: str | None = None,
    session: Any | None = None,
) -> tuple[str, dict[str, Any] | None, list[str]]:
    """Validate and reconcile GitHub description, homepage, and topics via REST API."""
    manifest, validation_errors = load_metadata_file(
        metadata_path, repo_root=repo_root, check_asset_file=True
    )
    if validation_errors or manifest is None:
        return "error", None, validation_errors

    try:
        owner, repo_name = split_repository_slug(repo)
    except ValueError as exc:
        return "error", None, [f"apply metadata ({repo}): {exc}"]

    planned = build_planned_payloads(manifest)
    if dry_run:
        return "dry-run:plan", planned, []

    clean_ref = (github_ref or "").strip()
    if clean_ref and clean_ref != MAIN_REF:
        return (
            "error",
            None,
            [
                f"apply metadata ({repo}): --apply is restricted to {MAIN_REF!r}, "
                f"got {clean_ref!r}"
            ],
        )

    try:
        effective_token = resolve_metadata_apply_token(
            repo,
            token=token,
            app_id=app_id,
            app_private_key=app_private_key,
            require_app_token=require_app_token,
            session=session,
        )
    except (OSError, ValueError, RuntimeError, requests.RequestException) as exc:
        return "error", None, [f"apply metadata ({repo}): {exc}"]

    headers = build_github_api_headers(effective_token)
    http = session if session is not None else requests
    repo_url = f"https://api.github.com/repos/{owner}/{repo_name}"

    try:
        patch_resp = http.patch(
            repo_url,
            headers=headers,
            json=planned["patch_repo"],
            timeout=30,
        )
        patch_resp.raise_for_status()

        topics_resp = http.put(
            f"{repo_url}/topics",
            headers=headers,
            json=planned["put_topics"],
            timeout=30,
        )
        topics_resp.raise_for_status()
    except (OSError, ValueError, requests.RequestException) as exc:
        return (
            "error",
            None,
            [f"apply metadata ({repo}): GitHub REST API write failed ({exc})"],
        )

    verify_errors = audit_live_metadata(
        repo,
        effective_token,
        metadata_path=metadata_path,
        repo_root=repo_root,
        check_social_preview=False,
        session=session,
    )
    if verify_errors:
        return "error", planned, verify_errors
    return "updated", planned, []


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments for repository metadata validation, sync, and live audit."""
    parser = argparse.ArgumentParser(
        description="Validate, sync, and audit Sortify GitHub repository metadata."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate .github/repository-metadata.json and social preview PNG offline (default).",
    )
    parser.add_argument(
        "--metadata-file",
        type=Path,
        default=DEFAULT_METADATA_PATH,
        help="Path to canonical metadata JSON manifest (default: .github/repository-metadata.json).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Audit live GitHub description, homepage, topics, and custom OpenGraph image.",
    )
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="Report live description, homepage, topic drift, custom OpenGraph status, has_issues status, and admin recovery steps.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Reconcile description, homepage, and topics via GitHub REST API (main branch only).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned PATCH/PUT REST payloads for --apply without mutating GitHub.",
    )
    parser.add_argument(
        "--require-app-token",
        action="store_true",
        help="Require GitHub App credentials scoped to administration:write when running --apply.",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPOSITORY),
        help="GitHub repository in 'owner/repo' format (default: $GITHUB_REPOSITORY or 'fderuiter/sortify').",
    )
    parser.add_argument(
        "--ref",
        default=os.environ.get("GITHUB_REF", ""),
        help="Git ref guard for --apply (default: $GITHUB_REF; non-empty refs must equal refs/heads/main).",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"),
        help="GitHub API token for --live/--apply (default: $GITHUB_TOKEN or $GH_TOKEN).",
    )
    return parser.parse_args(argv)


def _resolve_app_credentials_from_env() -> tuple[str | None, str | None]:
    app_id = os.environ.get(METADATA_SYNC_APP_ID_ENV) or os.environ.get(
        FALLBACK_APP_ID_ENV
    )
    app_key = os.environ.get(METADATA_SYNC_APP_PRIVATE_KEY_ENV) or os.environ.get(
        FALLBACK_APP_PRIVATE_KEY_ENV
    )
    return app_id, app_key


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    args = parse_args(argv)
    if args.dry_run and not args.apply:
        print("ERROR: --dry-run requires --apply.", file=sys.stderr)
        return 1

    run_check = args.check or (not args.live and not args.apply and not args.preflight)
    errors: list[str] = []
    apply_action: str | None = None
    planned_payloads: dict[str, Any] | None = None

    if run_check:
        _, check_errors = load_metadata_file(args.metadata_file)
        errors.extend(check_errors)

    if args.apply:
        app_id, app_key = _resolve_app_credentials_from_env()
        apply_action, planned_payloads, apply_errors = apply_metadata(
            args.repo,
            args.token,
            metadata_path=args.metadata_file,
            dry_run=args.dry_run,
            app_id=app_id,
            app_private_key=app_key,
            require_app_token=args.require_app_token,
            github_ref=args.ref,
        )
        errors.extend(apply_errors)

    if args.preflight:
        preflight_report = preflight_repository_metadata(
            args.repo,
            args.token,
            metadata_path=args.metadata_file,
        )
        print(format_metadata_preflight_report(preflight_report))
        errors.extend(preflight_report.get("errors") or [])
    elif args.live:
        errors.extend(
            audit_live_metadata(
                args.repo,
                args.token,
                metadata_path=args.metadata_file,
            )
        )

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    if args.apply and args.dry_run and planned_payloads is not None:
        print(
            f"DRY-RUN ({apply_action}): planned GitHub REST payloads for {args.repo}:"
        )
        print(json.dumps(planned_payloads, indent=2))

    modes: list[str] = []
    if run_check:
        modes.append("repository metadata manifest and social preview")
    if args.apply:
        if args.dry_run:
            modes.append(f"metadata apply dry-run ({args.repo}, {apply_action})")
        else:
            modes.append(
                f"metadata apply ({args.repo}, {apply_action}) and post-apply verification"
            )
    if args.preflight:
        modes.append(f"repository metadata preflight ({args.repo})")
    elif args.live:
        modes.append(f"live repository metadata ({args.repo})")
    print(f"OK: verified {', '.join(modes)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
