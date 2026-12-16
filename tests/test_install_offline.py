import os
import stat
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scripts.install_offline import (
    _extract_and_install_offline,
    offline_install,
    safe_extract_zip,
)
from scripts.prepare_offline import export_offline_requirements


@pytest.fixture(scope="module")
def exported_offline_manifest(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Export requirements.txt from uv.lock into a temporary directory once per module."""
    repo_root = Path(__file__).resolve().parent.parent
    out_file = tmp_path_factory.mktemp("offline_manifest") / "requirements.txt"
    export_offline_requirements(out_file, cwd=repo_root)
    return out_file


def test_safe_extract_zip_valid(tmp_path):
    """Test extracting a valid zip archive with no path traversal."""
    zip_path = tmp_path / "valid.zip"
    extract_dir = tmp_path / "extracted"

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("test.txt", "hello world")
        zf.writestr("sub/data.txt", "nested content")

    safe_extract_zip(zip_path, extract_dir)

    assert (extract_dir / "test.txt").exists()
    assert (extract_dir / "test.txt").read_text() == "hello world"
    assert (extract_dir / "sub" / "data.txt").exists()
    assert (extract_dir / "sub" / "data.txt").read_text() == "nested content"

    if sys.platform != "win32":
        mode = stat.S_IMODE(os.stat(extract_dir).st_mode)
        assert mode == 0o700


def test_safe_extract_zip_relative_traversal_aborts(tmp_path):
    """Test that safe_extract_zip aborts when a relative directory traversal path is present."""
    zip_path = tmp_path / "traversal.zip"
    extract_dir = tmp_path / "target"

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("../escaped.txt", "malicious payload")

    with pytest.raises(ValueError, match="Directory traversal"):
        safe_extract_zip(zip_path, extract_dir)

    assert not (tmp_path / "escaped.txt").exists()


def test_safe_extract_zip_deep_relative_traversal_aborts(tmp_path):
    """Test that safe_extract_zip rejects nested relative directory traversal."""
    zip_path = tmp_path / "nested_traversal.zip"
    extract_dir = tmp_path / "target"

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("sub/../../escaped.txt", "malicious payload")

    with pytest.raises(ValueError, match="Directory traversal"):
        safe_extract_zip(zip_path, extract_dir)

    assert not (tmp_path / "escaped.txt").exists()


def test_safe_extract_zip_absolute_path_aborts(tmp_path):
    """Test that safe_extract_zip rejects absolute member paths."""
    zip_path = tmp_path / "absolute.zip"
    extract_dir = tmp_path / "target"

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("/tmp/abs_file.txt", "malicious payload")

    with pytest.raises(ValueError, match="Directory traversal or absolute path"):
        safe_extract_zip(zip_path, extract_dir)


def test_safe_extract_zip_windows_drive_letter_aborts(tmp_path):
    """Test that safe_extract_zip rejects Windows drive letter member paths."""
    zip_path = tmp_path / "win_drive.zip"
    extract_dir = tmp_path / "target"

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("C:/System32/cmd.exe", "malicious payload")

    with pytest.raises(ValueError, match="Directory traversal or absolute path"):
        safe_extract_zip(zip_path, extract_dir)


@patch("scripts.install_offline.subprocess.run")
@patch("scripts.install_offline.os.path.exists")
@patch("scripts.install_offline.os.path.isdir")
def test_extract_and_install_offline_requires_hashes(
    mock_isdir, mock_exists, mock_run, monkeypatch
):
    """Test that _extract_and_install_offline passes --python, --require-hashes, --no-deps, requirements.txt, and app_wheel.txt."""
    from scripts.offline_bundle_utils import venv_python_path

    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    mock_exists.side_effect = lambda path: path != "offline_bundle.zip"
    mock_isdir.return_value = True

    target_venv = _extract_and_install_offline("uv")
    assert target_venv == Path(".venv-offline")

    mock_run.assert_called_once()
    args, _kwargs = mock_run.call_args
    cmd = args[0]

    assert cmd[:3] == ["uv", "pip", "install"]
    assert "--python" in cmd
    assert cmd[cmd.index("--python") + 1] == str(
        venv_python_path(Path(".venv-offline"))
    )
    assert "--offline" in cmd
    assert "--no-index" in cmd
    assert "--require-hashes" in cmd
    assert "--no-deps" in cmd
    assert "-r" in cmd
    assert "offline_bundle/requirements.txt" in cmd
    assert "offline_bundle/app_wheel.txt" in cmd


def test_offline_requirements_manifest_specifies_hashes(
    exported_offline_manifest: Path,
):
    """Verify that uv.lock exports a hash-pinned requirements.txt and offline_bundle/requirements.txt is untracked."""
    repo_root = Path(__file__).resolve().parent.parent
    assert not (repo_root / "offline_bundle" / "requirements.txt").exists(), (
        "offline_bundle/requirements.txt must not be tracked in the repository"
    )
    assert exported_offline_manifest.is_file()

    lines = exported_offline_manifest.read_text(encoding="utf-8").splitlines()
    entries = []
    current_entry = []

    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        current_entry.append(stripped.rstrip("\\").strip())
        if not raw_line.rstrip().endswith("\\"):
            entries.append(" ".join(current_entry))
            current_entry = []

    if current_entry:
        entries.append(" ".join(current_entry))

    assert len(entries) > 0, "offline_bundle/requirements.txt must not be empty"

    for entry in entries:
        parts = entry.split()
        package_spec = parts[0]
        hashes = [p for p in parts if p.startswith("--hash=")]
        assert len(hashes) >= 1, (
            f"Package '{package_spec}' does not specify at least one cryptographic hash: {entry}"
        )
        for h in hashes:
            assert h.startswith("--hash=sha256:"), (
                f"Expected sha256 hash for package '{package_spec}', found: {h}"
            )


def test_offline_requirements_manifest_covers_base_and_ml_packages(
    exported_offline_manifest: Path,
):
    """Verify that exported requirements.txt pins all base and ml packages and CPU torch."""
    from scripts.prepare_offline import (
        _load_required_project_packages,
        _parse_manifest_entries,
    )

    repo_root = Path(__file__).resolve().parent.parent
    pyproject_file = repo_root / "pyproject.toml"

    base_deps, ml_deps = _load_required_project_packages(pyproject_file)
    assert {
        "easyocr",
        "transformers",
        "onnxruntime",
        "llama-cpp-python",
        "torch",
    }.issubset(ml_deps)

    entries = _parse_manifest_entries(
        exported_offline_manifest.read_text(encoding="utf-8")
    )
    pinned_names = {str(item["name"]) for item in entries}
    active_names = {str(item["name"]) for item in entries if item["active"]}

    missing_base = base_deps - active_names
    missing_ml = ml_deps - active_names
    assert not missing_base, f"Missing base dependencies in manifest: {missing_base}"
    assert not missing_ml, f"Missing ml dependencies in manifest: {missing_ml}"

    # Verify CPU PyTorch is pinned and no CUDA/NVIDIA packages appear
    torch_specs = [str(item["spec"]) for item in entries if item["name"] == "torch"]
    assert any("+cpu" in spec for spec in torch_specs), (
        f"Expected CPU PyTorch (+cpu) entry in manifest, found: {torch_specs}"
    )
    for name in pinned_names:
        assert not name.startswith(("nvidia-", "cuda-")), (
            f"Unexpected GPU package '{name}' in offline_bundle/requirements.txt"
        )
    for item in entries:
        spec = str(item["spec"])
        assert "+cu" not in spec and "cuda" not in spec.lower(), (
            f"Unexpected CUDA build tag in offline_bundle/requirements.txt: {spec}"
        )


def test_offline_requirements_manifest_sympy_mpmath_compatibility(
    exported_offline_manifest: Path,
):
    """Verify sympy and mpmath pins exported from uv.lock satisfy sympy's upper bound."""
    from packaging.version import Version

    from scripts.prepare_offline import _parse_manifest_entries

    entries = _parse_manifest_entries(
        exported_offline_manifest.read_text(encoding="utf-8")
    )

    pinned_versions = {
        str(item["name"]): str(item["spec"]).split("==", 1)[1].split(";", 1)[0].strip()
        for item in entries
        if item["active"] and "==" in str(item["spec"])
    }
    if "sympy" in pinned_versions:
        assert "mpmath" in pinned_versions, (
            "sympy is present in offline_bundle/requirements.txt, so mpmath must also be pinned"
        )
        sympy_ver = Version(pinned_versions["sympy"].split("+", 1)[0])
        mpmath_ver = Version(pinned_versions["mpmath"].split("+", 1)[0])
        if sympy_ver <= Version("1.14.0"):
            assert Version("1.1.0") <= mpmath_ver < Version("1.4"), (
                f"sympy=={sympy_ver} requires mpmath>=1.1.0,<1.4, "
                f"found mpmath=={mpmath_ver} in offline_bundle/requirements.txt"
            )


@patch("scripts.install_offline.safe_extract_zip")
@patch("scripts.install_offline.os.path.exists", return_value=True)
def test_extract_and_install_offline_traversal_exit(mock_exists, mock_extract):
    """Test that extraction failure due to directory traversal exits with status code 1."""
    mock_extract.side_effect = ValueError("Directory traversal attempt detected")

    with pytest.raises(SystemExit) as exc_info:
        _extract_and_install_offline("uv")

    assert exc_info.value.code == 1


@patch("scripts.install_offline.subprocess.run")
@patch("scripts.install_offline.os.path.exists")
@patch("scripts.install_offline.os.path.isdir")
def test_extract_and_install_offline_hash_mismatch_exit(
    mock_isdir, mock_exists, mock_run
):
    """Test that installation failure (e.g. hash mismatch) exits with status code 1."""
    mock_exists.side_effect = lambda path: (
        False if path == "offline_bundle.zip" else True
    )
    mock_isdir.return_value = True
    mock_run.side_effect = subprocess.CalledProcessError(1, "uv pip install")

    with pytest.raises(SystemExit) as exc_info:
        _extract_and_install_offline("uv")

    assert exc_info.value.code == 1


@patch("scripts.install_offline._extract_and_install_offline")
@patch("scripts.install_offline.get_uv_cmd", return_value="uv")
def test_offline_install_subcommand(mock_get_uv, mock_extract_install):
    """Test offline_install function runner."""
    args = MagicMock()
    offline_install(args)
    mock_extract_install.assert_called_once_with("uv")


def test_end_to_end_bundle_zip_installs_with_require_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify offline_bundle.zip carrying hash-pinned requirements.txt and app_wheel.txt installs via uv --require-hashes."""
    import hashlib
    import shutil

    from scripts.install_offline import main as install_main

    def _make_minimal_wheel(
        target_dir: Path, dist_name: str, version: str
    ) -> tuple[Path, str]:
        norm_dist = dist_name.replace("-", "_")
        whl_path = target_dir / f"{norm_dist}-{version}-py3-none-any.whl"
        dist_info = f"{norm_dist}-{version}.dist-info"
        metadata = f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n"
        wheel_meta = (
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
            "Tag: py3-none-any\n"
        )
        init_py = f"__version__ = {version!r}\n"
        records = []
        files = [
            (f"{norm_dist}/__init__.py", init_py.encode("utf-8")),
            (f"{dist_info}/METADATA", metadata.encode("utf-8")),
            (f"{dist_info}/WHEEL", wheel_meta.encode("utf-8")),
        ]
        with zipfile.ZipFile(whl_path, "w") as zf:
            for arc_name, data in files:
                zf.writestr(arc_name, data)
                digest = hashlib.sha256(data).hexdigest()
                records.append(f"{arc_name},sha256={digest},{len(data)}")
            records.append(f"{dist_info}/RECORD,,")
            zf.writestr(f"{dist_info}/RECORD", "\n".join(records) + "\n")
        return whl_path, hashlib.sha256(whl_path.read_bytes()).hexdigest()

    build_stage = tmp_path / "build_stage" / "offline_bundle"
    wheels_dir = build_stage / "wheels"
    wheels_dir.mkdir(parents=True)

    _, dep_sha = _make_minimal_wheel(wheels_dir, "demo-dep", "1.2.3")
    _, app_sha = _make_minimal_wheel(wheels_dir, "smart-autosorter", "0.1.0")

    (build_stage / "requirements.txt").write_text(
        f"demo-dep==1.2.3 --hash=sha256:{dep_sha}\n", encoding="utf-8"
    )
    (build_stage / "app_wheel.txt").write_text(
        f"smart-autosorter==0.1.0 --hash=sha256:{app_sha}\n", encoding="utf-8"
    )

    airgap_host = tmp_path / "airgap_host"
    airgap_host.mkdir()
    shutil.make_archive(str(airgap_host / "offline_bundle"), "zip", str(build_stage))

    monkeypatch.chdir(airgap_host)
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)

    install_main(["offline-install"])

    from scripts.offline_bundle_utils import venv_python_path

    venv_py = venv_python_path(airgap_host / ".venv")
    res = subprocess.run(
        [
            str(venv_py),
            "-c",
            "import demo_dep, smart_autosorter; print(demo_dep.__version__, smart_autosorter.__version__)",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.stdout.strip() == "1.2.3 0.1.0"


def test_hydrate_offline_model_bundle_delegates_to_venv_python_on_import_error(
    tmp_path: Path,
):
    """Verify hydration delegates to venv_python when host interpreter lacks project deps (e.g. uv run --no-project)."""
    from scripts.install_offline import _hydrate_offline_model_bundle

    bundle_dir = tmp_path / "offline_bundle"
    model_dir = bundle_dir / "model"
    model_dir.mkdir(parents=True)
    (model_dir / "model.onnx").write_bytes(b"fake-onnx")
    fake_venv_python = tmp_path / "venv_python"
    fake_venv_python.write_text("#!/bin/sh\n", encoding="utf-8")

    with (
        patch(
            "smart_autosorter.core.downloader.get_user_model_dir",
            side_effect=ModuleNotFoundError("No module named 'pydantic'"),
        ),
        patch("scripts.install_offline.subprocess.run") as mock_run,
    ):
        mock_run.return_value = MagicMock(returncode=0)
        assert (
            _hydrate_offline_model_bundle(
                bundle_dir=bundle_dir,
                zip_path=tmp_path / "missing.zip",
                venv_python=fake_venv_python,
            )
            is True
        )
        mock_run.assert_called_once()
        cmd = mock_run.call_args.args[0]
        assert cmd[0] == str(fake_venv_python)
        assert cmd[1] == "-c"
        assert str(bundle_dir) in cmd

        mock_run.reset_mock()
        mock_run.return_value = MagicMock(returncode=2)
        assert (
            _hydrate_offline_model_bundle(
                bundle_dir=bundle_dir,
                zip_path=tmp_path / "missing.zip",
                venv_python=fake_venv_python,
            )
            is False
        )

        mock_run.reset_mock()
        mock_run.return_value = MagicMock(returncode=1)
        with pytest.raises(RuntimeError, match="exit code 1"):
            _hydrate_offline_model_bundle(
                bundle_dir=bundle_dir,
                zip_path=tmp_path / "missing.zip",
                venv_python=fake_venv_python,
            )

        # Without venv_python, falls back gracefully instead of crashing with ModuleNotFoundError
        assert (
            _hydrate_offline_model_bundle(
                bundle_dir=bundle_dir,
                zip_path=tmp_path / "missing.zip",
            )
            is False
        )
