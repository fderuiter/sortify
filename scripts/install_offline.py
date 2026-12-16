#!/usr/bin/env python3
"""Offline installation and verification script."""

import argparse
import calendar
import contextlib
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.offline_bundle_utils import (  # noqa: E402
    APP_WHEEL_MANIFEST_REL_PATH,
    OFFLINE_REQUIREMENTS_REL_PATH,
    resolve_target_venv,
    venv_python_path,
)


def safe_extract_zip(zip_path, extract_to):
    """Safely extract a ZIP archive while enforcing restricted permissions and validating member paths."""
    resolved_extract_to = Path(extract_to).resolve()

    # Enforce restricted host directory access permissions (0o700) on target directory
    os.makedirs(resolved_extract_to, mode=0o700, exist_ok=True)
    if sys.platform != "win32":
        os.chmod(resolved_extract_to, 0o700)

    with zipfile.ZipFile(zip_path, "r") as zip_ref:
        for member in zip_ref.infolist():
            member_path = member.filename
            normalized_path = member_path.replace("\\", "/")

            # Inspect archive paths inline for absolute paths or relative directory traversal
            if (
                os.path.isabs(member_path)
                or normalized_path.startswith("/")
                or bool(re.match(r"^[a-zA-Z]:", member_path))
            ):
                raise ValueError(
                    f"Directory traversal or absolute path detected in archive member: '{member_path}'"
                )

            parts = Path(normalized_path).parts
            if ".." in parts:
                raise ValueError(
                    f"Directory traversal detected in archive member: '{member_path}'"
                )

            # Resolve target path and verify it stays strictly inside resolved_extract_to
            target_path = (resolved_extract_to / normalized_path).resolve()
            try:
                target_path.relative_to(resolved_extract_to)
            except ValueError:
                raise ValueError(
                    f"Directory traversal attempt detected: member path '{member_path}' resolves outside target directory"
                )

        # Extract all members safely once validated
        for member in zip_ref.infolist():
            zip_ref.extract(member, resolved_extract_to)
            target_file = resolved_extract_to / member.filename
            if member.is_dir():
                if sys.platform != "win32":
                    try:
                        os.chmod(target_file, 0o700)
                    except OSError:
                        pass
            elif os.path.isfile(target_file):
                member_epoch = calendar.timegm(member.date_time)
                with contextlib.suppress(OSError):
                    os.utime(target_file, (member_epoch, member_epoch))


def get_uv_cmd():
    """Retrieve the path to the uv executable or exit if not found."""
    uv_cmd = shutil.which("uv")
    if not uv_cmd:
        local_uv = os.path.expanduser("~/.local/bin/uv")
        if os.path.exists(local_uv):
            return local_uv
        if os.path.exists(local_uv + ".exe"):
            return local_uv + ".exe"
        print("uv package manager not found.")
        print("Error: uv is not installed.")
        print("Please install uv manually before running this setup script.")
        print("")
        print("Installation instructions:")
        print("Run the following command in your terminal:")
        print("  curl -LsSf https://astral.sh/uv/install.sh | sh")
        print("")
        print(
            "Or refer to the official documentation: https://docs.astral.sh/uv/getting-started/installation/"
        )
        sys.exit(1)
    return uv_cmd


def _hydrate_offline_model_bundle(
    bundle_dir: Path | str = "offline_bundle",
    zip_path: Path | str = "offline_bundle.zip",
    target_model_dir: Path | str | None = None,
    venv_python: Path | str | None = None,
) -> bool:
    """Verify and hydrate bundled ONNX model weights into ``get_app_dir() / 'model'``."""
    bundle_path = Path(bundle_dir)
    bundle_model_dir = bundle_path / "model"
    archive_path = Path(zip_path)

    has_extracted_model = (
        bundle_model_dir.is_dir() and (bundle_model_dir / "model.onnx").is_file()
    )
    has_archive = archive_path.is_file()
    if not has_extracted_model and not has_archive:
        return False

    try:
        from smart_autosorter.core.downloader import (
            _REQUIRED_BUNDLE_FILES,
            _VERIFICATION_CACHE,
            _VERIFICATION_CACHE_LOCK,
            get_user_model_dir,
            verify_downloaded_model,
        )
        from smart_autosorter.core.offline_loader import OfflineModelLoader
        from smart_autosorter.core.shared_registry import SharedModelRegistry

        dest_dir = (
            Path(target_model_dir) if target_model_dir else Path(get_user_model_dir())
        )
    except ImportError as exc:
        if venv_python is not None:
            venv_python_obj = Path(venv_python)
            if venv_python_obj.is_file() and os.path.abspath(
                venv_python_obj
            ) != os.path.abspath(sys.executable):
                helper_code = (
                    "import importlib.util, sys; "
                    "spec = importlib.util.spec_from_file_location("
                    "'_sortify_install_offline', sys.argv[1]); "
                    "assert spec is not None and spec.loader is not None; "
                    "mod = importlib.util.module_from_spec(spec); "
                    "spec.loader.exec_module(mod); "
                    "hydrated = mod._hydrate_offline_model_bundle("
                    "sys.argv[2], sys.argv[3], sys.argv[4] or None); "
                    "sys.exit(0 if hydrated else 2)"
                )
                result = subprocess.run(
                    [
                        str(venv_python_obj),
                        "-c",
                        helper_code,
                        str(Path(__file__).resolve()),
                        str(bundle_dir),
                        str(zip_path),
                        str(target_model_dir) if target_model_dir is not None else "",
                    ],
                    check=False,
                )
                if result.returncode == 0:
                    return True
                if result.returncode == 2:
                    return False
                raise RuntimeError(
                    f"Offline model hydration subprocess failed with exit code {result.returncode}."
                )
        print(
            f"Warning: Could not import smart_autosorter modules for model hydration: {exc}"
        )
        return False

    if has_extracted_model:
        if not verify_downloaded_model(str(bundle_model_dir)):
            raise ValueError(
                f"Offline bundle model weights at '{bundle_model_dir}' failed SHA-256 verification."
            )
        expected_hashes = SharedModelRegistry.get_instance().get_expected_hashes(
            "model_download"
        )
        tracked_names = sorted(
            set(_REQUIRED_BUNDLE_FILES) | set(expected_hashes.keys())
        )
        dest_dir.mkdir(parents=True, exist_ok=True)
        for fname in tracked_names:
            src_f = bundle_model_dir / fname
            if src_f.is_file():
                shutil.copy2(src_f, dest_dir / fname)
        if not verify_downloaded_model(str(dest_dir)):
            raise ValueError(
                f"Hydrated ONNX model weights at '{dest_dir}' failed SHA-256 verification."
            )
        with _VERIFICATION_CACHE_LOCK:
            _VERIFICATION_CACHE.pop(os.path.abspath(str(dest_dir)), None)
        print(f"Hydrated verified ONNX model weights into {dest_dir}.")
        return True

    if has_archive:
        with zipfile.ZipFile(archive_path, "r") as zf:
            has_model_member = any(
                m.filename.replace("\\", "/").endswith("model.onnx")
                for m in zf.infolist()
                if not m.is_dir()
            )
        if not has_model_member:
            return False
        hydrated = OfflineModelLoader.hydrate_sidecar_models(
            sidecar_zip_path=str(archive_path),
            target_dir=str(dest_dir),
        )
        if hydrated:
            print(f"Hydrated verified ONNX model weights into {dest_dir}.")
        return hydrated

    return False


def _extract_and_install_offline(
    uv_cmd: str, venv_dir: str | os.PathLike[str] | None = None
) -> Path:
    if os.path.exists("offline_bundle.zip"):
        print("Detected offline_bundle.zip. Extracting...")
        try:
            safe_extract_zip("offline_bundle.zip", "offline_bundle")
        except Exception as e:
            print(f"Error extracting bundle: {e}")
            sys.exit(1)
    elif not os.path.isdir("offline_bundle"):
        print("Error: offline_bundle.zip not found.")
        sys.exit(1)

    for manifest_path in (
        OFFLINE_REQUIREMENTS_REL_PATH,
        APP_WHEEL_MANIFEST_REL_PATH,
    ):
        if not os.path.exists(manifest_path):
            print(f"Error: {manifest_path} not found.")
            sys.exit(1)

    target_venv = resolve_target_venv(venv_dir, path_exists=os.path.exists)
    venv_python = venv_python_path(target_venv)

    print(f"Using offline wheels from bundle into {target_venv}...")
    try:
        if not os.path.isdir(target_venv):
            subprocess.run([uv_cmd, "venv", str(target_venv)], check=True)
        subprocess.run(
            [
                uv_cmd,
                "pip",
                "install",
                "--python",
                str(venv_python),
                "--offline",
                "--no-index",
                "--find-links",
                "offline_bundle/wheels",
                "--require-hashes",
                "--no-deps",
                "-r",
                OFFLINE_REQUIREMENTS_REL_PATH,
                "-r",
                APP_WHEEL_MANIFEST_REL_PATH,
            ],
            check=True,
        )
    except subprocess.CalledProcessError as e:
        print(f"Package synchronization failed: {e}")
        sys.exit(1)

    try:
        _hydrate_offline_model_bundle(
            "offline_bundle",
            "offline_bundle.zip",
            venv_python=venv_python,
        )
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError) as e:
        print(f"Error hydrating offline ONNX model bundle: {e}")
        sys.exit(1)

    return target_venv


def offline_install(args):
    """Air-gapped installation mode."""
    print("Starting offline installation...")
    uv_cmd = get_uv_cmd()

    venv_arg = getattr(args, "venv", None)
    if isinstance(venv_arg, (str, Path)):
        _extract_and_install_offline(uv_cmd, venv_dir=venv_arg)
    else:
        _extract_and_install_offline(uv_cmd)

    print("Offline installation complete.")


def main(argv: list[str] | None = None):
    """Execute the offline installation runner."""
    parser = argparse.ArgumentParser(
        description="Offline install runner for Smart AutoSorter AI Pro."
    )
    parser.add_argument(
        "--venv",
        default=None,
        help="Target virtual environment directory for offline installation.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    offline_parser = subparsers.add_parser(
        "offline-install", help="Perform offline installation"
    )
    offline_parser.add_argument(
        "--venv",
        default=argparse.SUPPRESS,
        help="Target virtual environment directory for offline installation.",
    )
    offline_parser.set_defaults(func=offline_install)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
