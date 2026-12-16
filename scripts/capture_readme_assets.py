"""Deterministically capture README visual assets from the live Textual TUI.

Generates light and dark Textual TUI SVGs against a seeded demo plan and
optionally rasterizes ``docs/assets/social-preview.svg`` to a 1280x640 PNG
using headless Chromium when available.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

ASSETS_DIR = REPO_ROOT / "docs" / "assets"
FOOTER_MARKER = "&#160;^q&#160;"

DEMO_PLAN: dict[str, Any] = {
    "Finance": {
        "q1_invoice.pdf": {
            "__type__": "file",
            "filepath": "/workspace/Downloads/q1_invoice.pdf",
            "target_filename": "q1_invoice.pdf",
            "confidence": 0.98,
            "category": "Finance",
        },
        "q2_budget.xlsx": {
            "__type__": "file",
            "filepath": "/workspace/Downloads/q2_budget.xlsx",
            "target_filename": "q2_budget.xlsx",
            "confidence": 0.93,
            "category": "Finance",
        },
        "receipt_2026_03.pdf": {
            "__type__": "file",
            "filepath": "/workspace/Downloads/receipt_2026_03.pdf",
            "target_filename": "receipt_2026_03.pdf",
            "confidence": 0.91,
            "category": "Finance",
        },
    },
    "Legal & Contracts": {
        "vendor_nda.docx": {
            "__type__": "file",
            "filepath": "/workspace/Downloads/vendor_nda.docx",
            "target_filename": "vendor_nda.docx",
            "confidence": 0.95,
            "category": "Legal",
        },
        "service_agreement_v2.pdf": {
            "__type__": "file",
            "filepath": "/workspace/Downloads/service_agreement_v2.pdf",
            "target_filename": "service_agreement_v2.pdf",
            "confidence": 0.89,
            "category": "Legal",
        },
    },
    "Engineering": {
        "architecture_notes.md": {
            "__type__": "file",
            "filepath": "/workspace/Downloads/architecture_notes.md",
            "target_filename": "architecture_notes.md",
            "confidence": 0.94,
            "category": "Engineering",
        },
        "telemetry_schema.json": {
            "__type__": "file",
            "filepath": "/workspace/Downloads/telemetry_schema.json",
            "target_filename": "telemetry_schema.json",
            "confidence": 0.88,
            "category": "Engineering",
        },
    },
}


def sanitize_svg(svg: str, prefix: str) -> str:
    """Normalize dynamic Rich terminal IDs, clock text, and dashes for determinism."""
    normalized = re.sub(r"terminal-\d+-", f"{prefix}-", svg)
    # Strip any Rich generator URL comment so SVG stays self-contained.
    normalized = re.sub(r"\s*<!--\s*Generated with Rich[^>]*-->\s*", "\n", normalized)
    # Normalize the live Textual Header clock (HH:MM:SS) for deterministic diffs.
    normalized = re.sub(r"\b\d{2}:\d{2}:\d{2}\b", "12:00:00", normalized)
    # Replace Textual's built-in Header em dash separator with a plain hyphen.
    normalized = normalized.replace("\u2014", "-").replace("\u2013", "-")
    return normalized.strip() + "\n"


async def capture_tui_svg(theme_name: str, prefix: str) -> str:
    """Render AutoSorterTUI headlessly in the requested Textual theme."""
    os.environ.setdefault("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    from smart_autosorter.config import AppSettings
    from smart_autosorter.ui.tui import AutoSorterTUI

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir="/workspace/Downloads")
    app.theme = theme_name

    async with app.run_test(size=(118, 30)) as pilot:
        app.plan = DEMO_PLAN
        app.rebuild_tree()
        await app.workers.wait_for_complete()

        previous: str | None = None
        for _ in range(80):
            await pilot.pause(0.05)
            raw_svg = app.export_screenshot()
            current = sanitize_svg(raw_svg, prefix=prefix)
            if FOOTER_MARKER in current and current == previous:
                return current
            previous = current

        return sanitize_svg(app.export_screenshot(), prefix=prefix)


def find_chromium() -> str | None:
    """Locate a local Chromium or Chrome executable for SVG-to-PNG rasterization."""
    candidates = [
        "google-chrome",
        "chromium",
        "chromium-browser",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    for candidate in candidates:
        resolved = shutil.which(candidate)
        if resolved:
            return resolved
        path_obj = Path(candidate)
        if path_obj.is_file() and os.access(path_obj, os.X_OK):
            return str(path_obj)
    return None


def rasterize_social_preview(svg_path: Path, png_path: Path) -> bool:
    """Render a 1280x640 PNG from social-preview.svg using headless Chromium."""
    chrome = find_chromium()
    if chrome is None:
        print(
            "Skipping social-preview.png rasterization: no Chromium binary found on PATH."
        )
        return False

    svg_markup = svg_path.read_text(encoding="utf-8")
    html_doc = (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<style>html,body{margin:0;padding:0;width:1280px;height:640px;overflow:hidden;background:#0d1117;}"
        "svg{display:block;width:1280px;height:640px;}</style></head>"
        f"<body>{svg_markup}</body></html>"
    )
    with tempfile.TemporaryDirectory(prefix="sortify-social-") as tmp_dir:
        html_path = Path(tmp_dir) / "social-preview.html"
        html_path.write_text(html_doc, encoding="utf-8")
        cmd = [
            chrome,
            "--headless=new",
            "--no-sandbox",
            "--disable-gpu",
            "--hide-scrollbars",
            "--window-size=1280,640",
            f"--screenshot={png_path}",
            html_path.as_uri(),
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if result.returncode != 0 or not png_path.is_file():
            print(
                f"Warning: Chromium exited with {result.returncode}: {result.stderr.strip()}"
            )
            return False

    print(f"Wrote {png_path.relative_to(REPO_ROOT)} ({png_path.stat().st_size} bytes)")
    return True


def main() -> int:
    """Run deterministic README asset capture."""
    parser = argparse.ArgumentParser(
        description="Capture deterministic light/dark Textual TUI SVGs and social preview PNG."
    )
    parser.add_argument(
        "--skip-png",
        action="store_true",
        help="Skip rasterizing docs/assets/social-preview.png with headless Chromium.",
    )
    args = parser.parse_args()

    ASSETS_DIR.mkdir(parents=True, exist_ok=True)

    captures = [
        ("textual-dark", "tui-dark", ASSETS_DIR / "tui-plan-dark.svg"),
        ("textual-light", "tui-light", ASSETS_DIR / "tui-plan-light.svg"),
    ]
    for theme_name, prefix, out_path in captures:
        svg = asyncio.run(capture_tui_svg(theme_name=theme_name, prefix=prefix))
        out_path.write_text(svg, encoding="utf-8")
        print(
            f"Wrote {out_path.relative_to(REPO_ROOT)} ({out_path.stat().st_size} bytes)"
        )

    social_svg = ASSETS_DIR / "social-preview.svg"
    social_png = ASSETS_DIR / "social-preview.png"
    if not args.skip_png and social_svg.is_file():
        rasterize_social_preview(social_svg, social_png)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
