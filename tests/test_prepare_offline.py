import io
import re
import sys
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scripts.prepare_offline import (
    _load_required_project_packages,
    _validate_manifest,
    export_offline_requirements,
    main,
)

DUMMY_HASH = "sha256:" + ("a" * 64)
REPO_ROOT = Path(__file__).resolve().parent.parent


def _exported_offline_reqs() -> str:
    """Export requirements.txt from the repository uv.lock into a temporary directory."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        out_file = Path(tmp_dir) / "requirements.txt"
        export_offline_requirements(out_file, cwd=REPO_ROOT)
        return out_file.read_text(encoding="utf-8")


EXPORTED_OFFLINE_REQS = _exported_offline_reqs()


def _build_mock_requirements(
    *,
    omit_packages: set[str] | None = None,
    include_hashes: bool = True,
    torch_lines: list[str] | None = None,
) -> str:
    """Build a mocked requirements.txt based on tracked uv.lock pins with optional test mutations."""
    omit = {p.lower().replace("_", "-") for p in (omit_packages or set())}
    logical_entries: list[str] = []
    cur: list[str] = []
    for raw_line in EXPORTED_OFFLINE_REQS.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        cont = raw_line.rstrip().endswith("\\")
        part = stripped[:-1].strip() if stripped.endswith("\\") else stripped
        if part:
            cur.append(part)
        if not cont and cur:
            logical_entries.append(" ".join(cur))
            cur = []
    if cur:
        logical_entries.append(" ".join(cur))

    out_lines: list[str] = []
    for entry in logical_entries:
        pkg_prefix = entry.split("==", 1)[0].split("[", 1)[0].strip().lower()
        pkg_norm = pkg_prefix.replace("_", "-").replace(".", "-")
        if pkg_norm in omit:
            continue
        if torch_lines is not None and pkg_norm in ("torch", "torchvision"):
            continue
        if not include_hashes:
            entry = entry.split(" --hash=", 1)[0].strip()
        out_lines.append(entry)

    if "torch" not in omit and torch_lines is not None:
        out_lines.extend(torch_lines)

    # Ensure all required pyproject packages are represented if TRACKED_OFFLINE_REQS was empty
    if not out_lines and not omit:
        base_deps, ml_deps = _load_required_project_packages()
        hash_suffix = f" --hash={DUMMY_HASH}" if include_hashes else ""
        out_lines = [
            f"{pkg}==1.0.0{hash_suffix}" for pkg in sorted(base_deps | ml_deps)
        ]

    return "\n".join(out_lines) + "\n"


def _default_cpu_torch_wheel() -> MagicMock:
    mock_wheel = MagicMock()
    mock_wheel.name = (
        "torch-2.15.0+cpu-cp312-cp312-linux_x86_64.whl"
        if sys.platform in ("win32", "linux")
        else "torch-2.15.0-cp312-none-macosx_11_0_arm64.whl"
    )
    mock_wheel.read_bytes.return_value = b"mock-torch-wheel"
    return mock_wheel


def _default_app_wheel(payload: bytes = b"mock-smart-autosorter-wheel") -> MagicMock:
    mock_wheel = MagicMock()
    mock_wheel.name = "smart_autosorter-0.1.0-py3-none-any.whl"
    mock_wheel.read_bytes.return_value = payload
    return mock_wheel


@patch(
    "scripts.prepare_offline.stage_verified_onnx_model",
    return_value=Path("offline_bundle/model"),
)
@patch("scripts.prepare_offline.subprocess.run")
@patch("scripts.prepare_offline.shutil.rmtree")
@patch("scripts.prepare_offline._create_deterministic_zip")
@patch("scripts.prepare_offline.Path.mkdir")
@patch("builtins.print")
def test_prepare_offline_cpu_success(
    mock_print, mock_mkdir, mock_archive, mock_rmtree, mock_run, mock_stage_model
):
    """Test that prepare_offline.py exports from uv.lock via uv export --frozen and succeeds with CPU wheels."""
    with patch("sys.argv", ["prepare_offline.py", "--cpu"]):
        with patch("sys.exit", side_effect=SystemExit) as mock_exit:
            mock_requirements = _build_mock_requirements()

            with (
                patch("pathlib.Path.exists", return_value=True),
                patch("builtins.open", create=True) as mock_open,
                patch("pathlib.Path.glob") as mock_glob,
            ):
                mock_file = MagicMock()
                mock_file.__enter__.return_value.read.return_value = mock_requirements
                mock_open.return_value = mock_file
                mock_glob.return_value = [
                    _default_cpu_torch_wheel(),
                    _default_app_wheel(),
                ]

                main()

                mock_exit.assert_not_called()
                mock_archive.assert_called_once_with(
                    Path("offline_bundle"), Path("offline_bundle.zip")
                )

                # Verify subprocess.run invocations (export, venv, download, uv build)
                assert mock_run.call_count == 4

                # Verify uv export uses --frozen --no-header --format requirements.txt --extra ml --no-dev --no-emit-project
                export_cmd = mock_run.call_args_list[0][0][0]
                assert export_cmd[:2] == ["uv", "export"]
                assert "--frozen" in export_cmd
                assert "--no-header" in export_cmd
                assert "--format" in export_cmd
                assert (
                    export_cmd[export_cmd.index("--format") + 1] == "requirements.txt"
                )
                assert "--extra" in export_cmd
                assert export_cmd[export_cmd.index("--extra") + 1] == "ml"
                assert "--no-dev" in export_cmd
                assert "--no-emit-project" in export_cmd

                # Verify pip download uses --require-hashes and --no-deps
                download_cmd = mock_run.call_args_list[2][0][0]
                assert "--require-hashes" in download_cmd
                assert "--no-deps" in download_cmd


@patch(
    "scripts.prepare_offline.stage_verified_onnx_model",
    return_value=Path("offline_bundle/model"),
)
@patch("scripts.prepare_offline.subprocess.run")
@patch("scripts.prepare_offline.shutil.rmtree")
@patch("scripts.prepare_offline._create_deterministic_zip")
@patch("scripts.prepare_offline.Path.mkdir")
@patch("builtins.print")
def test_prepare_offline_frozen_skips_compile_and_succeeds(
    mock_print, mock_mkdir, mock_archive, mock_rmtree, mock_run, mock_stage_model
):
    """Test that --frozen skips uv export and validates tracked requirements.txt."""
    with patch("sys.argv", ["prepare_offline.py", "--cpu", "--frozen"]):
        with patch("sys.exit", side_effect=SystemExit) as mock_exit:
            mock_requirements = _build_mock_requirements()

            with (
                patch("pathlib.Path.exists", return_value=True),
                patch("builtins.open", create=True) as mock_open,
                patch("pathlib.Path.glob") as mock_glob,
            ):
                mock_file = MagicMock()
                mock_file.__enter__.return_value.read.return_value = mock_requirements
                mock_open.return_value = mock_file
                mock_glob.return_value = [
                    _default_cpu_torch_wheel(),
                    _default_app_wheel(),
                ]

                main()

                mock_exit.assert_not_called()
                # Only uv venv --seed, pip download, and uv build --wheel should run (no uv export / compile)
                assert mock_run.call_count == 3
                for call in mock_run.call_args_list:
                    assert "compile" not in call[0][0]
                    assert "export" not in call[0][0]


@pytest.mark.parametrize(
    "manifest_kwargs",
    [
        {"omit_packages": {"easyocr", "llama-cpp-python"}},
        {"include_hashes": False},
        {
            "torch_lines": [
                f"torch==2.15.0 ; sys_platform == 'emscripten' --hash={DUMMY_HASH}"
            ]
        },
    ],
    ids=["missing_ml_packages", "missing_hashes", "zero_active_torch_entries"],
)
@patch("scripts.prepare_offline.subprocess.run")
@patch("scripts.prepare_offline.shutil.rmtree")
@patch("scripts.prepare_offline._create_deterministic_zip")
@patch("scripts.prepare_offline.Path.mkdir")
@patch("builtins.print")
def test_prepare_offline_frozen_fails_on_invalid_manifest(
    mock_print,
    mock_mkdir,
    mock_archive,
    mock_rmtree,
    mock_run,
    manifest_kwargs,
):
    """Test that --cpu --frozen exits with code 1 on missing ml packages, missing hashes, or zero active torch entries."""
    with patch("sys.argv", ["prepare_offline.py", "--cpu", "--frozen"]):
        with patch("sys.exit", side_effect=SystemExit) as mock_exit:
            mock_requirements = _build_mock_requirements(**manifest_kwargs)

            with (
                patch("pathlib.Path.exists", return_value=True),
                patch("builtins.open", create=True) as mock_open,
                patch("pathlib.Path.glob") as mock_glob,
            ):
                mock_file = MagicMock()
                mock_file.__enter__.return_value.read.return_value = mock_requirements
                mock_open.return_value = mock_file
                mock_glob.return_value = [_default_cpu_torch_wheel()]

                with pytest.raises(SystemExit):
                    main()

                mock_exit.assert_called_once_with(1)


@patch("scripts.prepare_offline.subprocess.run")
@patch("scripts.prepare_offline.shutil.rmtree")
@patch("scripts.prepare_offline._create_deterministic_zip")
@patch("scripts.prepare_offline.Path.mkdir")
@patch("builtins.print")
def test_prepare_offline_cpu_fails_on_zero_torch_wheels(
    mock_print, mock_mkdir, mock_archive, mock_rmtree, mock_run
):
    """Test that --cpu fails when zero torch wheels are present in offline_bundle/wheels."""
    with patch("sys.argv", ["prepare_offline.py", "--cpu", "--frozen"]):
        with patch("sys.exit", side_effect=SystemExit) as mock_exit:
            mock_requirements = _build_mock_requirements()

            non_torch_wheel = MagicMock()
            non_torch_wheel.name = "easyocr-1.7.2-py3-none-any.whl"

            with (
                patch("pathlib.Path.exists", return_value=True),
                patch("builtins.open", create=True) as mock_open,
                patch("pathlib.Path.glob", return_value=[non_torch_wheel]),
            ):
                mock_file = MagicMock()
                mock_file.__enter__.return_value.read.return_value = mock_requirements
                mock_open.return_value = mock_file

                with pytest.raises(SystemExit):
                    main()

                mock_exit.assert_called_once_with(1)


@patch("scripts.prepare_offline.subprocess.run")
@patch("scripts.prepare_offline.shutil.rmtree")
@patch("scripts.prepare_offline._create_deterministic_zip")
@patch("scripts.prepare_offline.Path.mkdir")
@patch("builtins.print")
def test_prepare_offline_cpu_fails_on_cuda_req(
    mock_print, mock_mkdir, mock_archive, mock_rmtree, mock_run
):
    """Test that prepare_offline.py fails if standard or CUDA PyTorch is found in requirements."""
    with patch("sys.argv", ["prepare_offline.py", "--cpu"]):
        with patch("sys.exit", side_effect=SystemExit) as mock_exit:
            mock_requirements = _build_mock_requirements(
                torch_lines=[f"torch==2.1.2+cu121 --hash={DUMMY_HASH}"]
            )

            with (
                patch("pathlib.Path.exists", return_value=True),
                patch("builtins.open", create=True) as mock_open,
                patch("pathlib.Path.glob") as mock_glob,
            ):
                mock_file = MagicMock()
                mock_file.__enter__.return_value.read.return_value = mock_requirements
                mock_open.return_value = mock_file
                mock_glob.return_value = []

                with pytest.raises(SystemExit):
                    main()

                mock_exit.assert_called_once_with(1)


@patch("scripts.prepare_offline.subprocess.run")
@patch("scripts.prepare_offline.shutil.rmtree")
@patch("scripts.prepare_offline._create_deterministic_zip")
@patch("scripts.prepare_offline.Path.mkdir")
@patch("builtins.print")
def test_prepare_offline_cpu_fails_on_cuda_wheel(
    mock_print, mock_mkdir, mock_archive, mock_rmtree, mock_run
):
    """Test that prepare_offline.py fails if a CUDA-enabled wheel is downloaded."""
    with patch("sys.argv", ["prepare_offline.py", "--cpu"]):
        with patch("sys.exit", side_effect=SystemExit) as mock_exit:
            mock_requirements = _build_mock_requirements()

            with (
                patch("pathlib.Path.exists", return_value=True),
                patch("builtins.open", create=True) as mock_open,
                patch("pathlib.Path.glob") as mock_glob,
            ):
                mock_file = MagicMock()
                mock_file.__enter__.return_value.read.return_value = mock_requirements
                mock_open.return_value = mock_file

                # Non-CPU wheel name
                mock_wheel = MagicMock()
                mock_wheel.name = "torch-2.1.2+cu121-cp310-cp310-linux_x86_64.whl"
                mock_glob.return_value = [mock_wheel]

                with pytest.raises(SystemExit):
                    main()

                mock_exit.assert_called_once_with(1)


@patch(
    "scripts.prepare_offline.stage_verified_onnx_model",
    return_value=Path("offline_bundle/model"),
)
@patch("scripts.prepare_offline.subprocess.run")
@patch("scripts.prepare_offline.shutil.rmtree")
@patch("scripts.prepare_offline._create_deterministic_zip")
@patch("builtins.print")
def test_prepare_offline_downloads_pep517_build_wheels_for_sdist(
    mock_print,
    mock_archive,
    mock_rmtree,
    mock_run,
    mock_stage_model,
    tmp_path,
    monkeypatch,
):
    """Test that PEP 517 build wheels are downloaded when an sdist like llama-cpp-python is present."""
    monkeypatch.chdir(tmp_path)
    bundle_dir = tmp_path / "offline_bundle"
    bundle_dir.mkdir()
    reqs_file = bundle_dir / "requirements.txt"
    reqs_file.write_text(_build_mock_requirements(), encoding="utf-8")

    def fake_run(cmd, *args, **kwargs):
        if "download" in cmd and "-r" in cmd:
            wheels_dir = bundle_dir / "wheels"
            sdist_path = wheels_dir / "llama_cpp_python-0.3.37.tar.gz"
            pyproject_bytes = (
                b'[build-system]\nrequires = ["scikit-build-core[pyproject]>=0.9.2"]\n'
                b'build-backend = "scikit_build_core.build"\n'
            )
            with tarfile.open(sdist_path, "w:gz") as tf:
                info = tarfile.TarInfo(name="llama_cpp_python-0.3.37/pyproject.toml")
                info.size = len(pyproject_bytes)
                tf.addfile(info, io.BytesIO(pyproject_bytes))

            torch_whl = wheels_dir / _default_cpu_torch_wheel().name
            torch_whl.write_bytes(b"wheel")
        elif cmd[:3] == ["uv", "build", "--wheel"]:
            out_dir = Path(cmd[cmd.index("--out-dir") + 1])
            (out_dir / "smart_autosorter-0.1.0-py3-none-any.whl").write_bytes(
                b"built-smart-autosorter-wheel"
            )

    mock_run.side_effect = fake_run

    with patch("sys.argv", ["prepare_offline.py", "--cpu", "--frozen"]):
        main()

    # Calls: 1) uv venv --seed, 2) pip download -r, 3) pip download --only-binary=:all:, 4) uv build --wheel
    assert mock_run.call_count == 4
    pep517_cmd = mock_run.call_args_list[2][0][0]
    assert "--only-binary=:all:" in pep517_cmd
    assert "scikit-build-core[pyproject]>=0.9.2" in pep517_cmd
    assert "cmake>=3.15" in pep517_cmd
    assert "ninja>=1.5" in pep517_cmd


@patch(
    "scripts.prepare_offline.stage_verified_onnx_model",
    return_value=Path("offline_bundle/model"),
)
@patch("scripts.prepare_offline.subprocess.run")
@patch("scripts.prepare_offline.shutil.rmtree")
@patch("scripts.prepare_offline._create_deterministic_zip")
@patch("scripts.prepare_offline.Path.mkdir")
@patch("builtins.print")
def test_prepare_offline_preserves_models(
    mock_print, mock_mkdir, mock_archive, mock_rmtree, mock_run, mock_stage_model
):
    """Test that prepare_offline.py does not delete the model weight subdirectories."""
    with patch("sys.argv", ["prepare_offline.py", "--cpu"]):
        with patch("sys.exit", side_effect=SystemExit) as mock_exit:
            mock_requirements = _build_mock_requirements()

            # We want to check that Path("offline_bundle") is not removed.
            # Only Path("offline_bundle/wheels") should be removed if it exists.
            deleted_paths = []

            def fake_rmtree(path, *args, **kwargs):
                deleted_paths.append(str(path))

            mock_rmtree.side_effect = fake_rmtree

            with (
                patch("pathlib.Path.exists", return_value=True),
                patch("builtins.open", create=True) as mock_open,
                patch("pathlib.Path.glob") as mock_glob,
            ):
                mock_file = MagicMock()
                mock_file.__enter__.return_value.read.return_value = mock_requirements
                mock_open.return_value = mock_file
                mock_glob.return_value = [
                    _default_cpu_torch_wheel(),
                    _default_app_wheel(),
                ]

                main()

                mock_exit.assert_not_called()
                # Verify that offline_bundle directory itself was not deleted
                assert "offline_bundle" not in deleted_paths
                # Verify that previous ZIP output was checked and wheels dir specifically deleted
                assert "offline_bundle/wheels" in deleted_paths or any(
                    "wheels" in p for p in deleted_paths
                )


def test_verify_lockfile_passes_on_synchronized_repository_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """--verify-lockfile exports uv.lock into a temp dir, validates it, and leaves the checkout clean."""
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    (workspace / "pyproject.toml").write_bytes(
        (REPO_ROOT / "pyproject.toml").read_bytes()
    )
    (workspace / "uv.lock").write_bytes((REPO_ROOT / "uv.lock").read_bytes())

    monkeypatch.chdir(workspace)
    with patch("sys.argv", ["prepare_offline.py", "--cpu", "--verify-lockfile"]):
        main()

    assert not (workspace / "offline_bundle").exists()
    assert not (workspace / "offline_bundle.zip").exists()

    # Export output is byte-for-byte deterministic regardless of output path
    export_a = tmp_path / "dir_a" / "requirements.txt"
    export_b = tmp_path / "nested" / "dir_b" / "other_name.txt"
    export_a.parent.mkdir(parents=True)
    export_b.parent.mkdir(parents=True)
    export_offline_requirements(export_a, cwd=workspace)
    export_offline_requirements(export_b, cwd=workspace)
    content_a = export_a.read_text(encoding="utf-8")
    content_b = export_b.read_text(encoding="utf-8")
    assert content_a == content_b
    assert not content_a.startswith("#")


@pytest.mark.parametrize(
    "mutation",
    [
        "pin_drift",
        "hash_mismatch",
        "missing_locked_transitive",
        "unexpected_extra_package",
    ],
)
def test_validate_manifest_fails_closed_on_uv_lock_divergence(mutation: str):
    """_validate_manifest must exit(1) whenever offline_bundle/requirements.txt diverges from uv.lock."""
    base_manifest = _build_mock_requirements()
    uv_lock_path = REPO_ROOT / "uv.lock"

    if mutation == "pin_drift":
        mutated = re.sub(
            r"(?m)^attrs==[^\s]+",
            "attrs==1999.1.1",
            base_manifest,
            count=1,
        )
    elif mutation == "hash_mismatch":
        bogus_hash = "sha256:" + ("f" * 64)
        mutated = re.sub(
            r"--hash=sha256:[0-9a-f]{64}",
            f"--hash={bogus_hash}",
            base_manifest,
            count=1,
        )
    elif mutation == "missing_locked_transitive":
        mutated = _build_mock_requirements(omit_packages={"annotated-types"})
    else:
        mutated = base_manifest + f"pytest==9.99.0 --hash={DUMMY_HASH}\n"

    assert mutated != base_manifest
    with pytest.raises(SystemExit) as exc_info:
        _validate_manifest(mutated, is_cpu=True, uv_lock_path=uv_lock_path)
    assert exc_info.value.code == 1


def test_validate_manifest_rejects_triton_in_cpu_mode(tmp_path, capsys):
    """_validate_manifest must exit(1) when triton appears in a CPU manifest."""
    manifest_with_triton = (
        _build_mock_requirements() + f"triton==3.9.0 --hash={DUMMY_HASH}\n"
    )
    with pytest.raises(SystemExit) as exc_info:
        _validate_manifest(
            manifest_with_triton,
            is_cpu=True,
            uv_lock_path=tmp_path / "missing.lock",
        )
    assert exc_info.value.code == 1
    captured = capsys.readouterr()
    assert "CUDA/GPU dependency found" in captured.out
    assert "triton" in captured.out


def test_normalize_archive_timestamps_and_extract_preserves_mtime(tmp_path):
    """Verify prepare_offline normalizes wheel/zip timestamps and install_offline preserves them."""
    import os
    import shutil
    import zipfile

    from scripts.install_offline import safe_extract_zip
    from scripts.prepare_offline import (
        NORMALIZED_ARCHIVE_DATE_TIME,
        NORMALIZED_ARCHIVE_EPOCH,
        _normalize_archive_timestamps,
    )

    bundle_dir = tmp_path / "offline_bundle"
    wheels_dir = bundle_dir / "wheels"
    wheels_dir.mkdir(parents=True)
    sdist = wheels_dir / "llama_cpp_python-0.3.37.tar.gz"
    sdist.write_bytes(b"deterministic-sdist-bytes")
    os.utime(sdist, (1710000123, 1710000123))

    _normalize_archive_timestamps(wheels_dir)
    assert int(sdist.stat().st_mtime) == NORMALIZED_ARCHIVE_EPOCH

    zip_base = tmp_path / "offline_bundle"
    shutil.make_archive(str(zip_base), "zip", str(bundle_dir))
    zip_path = tmp_path / "offline_bundle.zip"
    _normalize_archive_timestamps(wheels_dir, zip_path)

    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            assert info.date_time == NORMALIZED_ARCHIVE_DATE_TIME

    extracted = tmp_path / "extracted_bundle"
    safe_extract_zip(zip_path, extracted)
    extracted_sdist = extracted / "wheels" / "llama_cpp_python-0.3.37.tar.gz"
    assert extracted_sdist.read_bytes() == b"deterministic-sdist-bytes"
    assert int(extracted_sdist.stat().st_mtime) == NORMALIZED_ARCHIVE_EPOCH


def test_stage_verified_onnx_model_delegates_to_uv_on_import_error(tmp_path):
    """When host Python lacks project deps (uv --no-project), delegate ONNX staging via uv run --isolated --frozen --no-dev."""
    import builtins

    from scripts.prepare_offline import stage_verified_onnx_model

    bundle_dir = tmp_path / "offline_bundle"
    bundle_dir.mkdir(parents=True)

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "app.core.downloader":
            raise ModuleNotFoundError("No module named 'pydantic'")
        return real_import(name, *args, **kwargs)

    # 1. Successful delegation returns bundle_dir / "model"
    with (
        patch("builtins.__import__", side_effect=fake_import),
        patch("scripts.prepare_offline.subprocess.run") as mock_run,
    ):
        mock_run.return_value = MagicMock(returncode=0)
        result = stage_verified_onnx_model(bundle_dir)
        assert result == bundle_dir / "model"
        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        assert cmd[:6] == [
            "uv",
            "run",
            "--isolated",
            "--frozen",
            "--no-dev",
            "python",
        ]
        assert "_allow_uv_delegate=False" in cmd[7]
        assert "accept_ai_consent=(sys.argv[5] == '1')" in cmd[7]
        assert cmd[12] == "0"
        assert mock_run.call_args.kwargs["cwd"] == str(REPO_ROOT)

    # 1b. Delegation plumbs accept_ai_consent=True as argv flag "1"
    with (
        patch("builtins.__import__", side_effect=fake_import),
        patch("scripts.prepare_offline.subprocess.run") as mock_run,
    ):
        mock_run.return_value = MagicMock(returncode=0)
        result = stage_verified_onnx_model(bundle_dir, accept_ai_consent=True)
        assert result == bundle_dir / "model"
        mock_run.assert_called_once()
        cmd = mock_run.call_args[0][0]
        assert cmd[12] == "1"

    # 2. Subprocess failure fails closed with RuntimeError
    with (
        patch("builtins.__import__", side_effect=fake_import),
        patch("scripts.prepare_offline.subprocess.run") as mock_run,
    ):
        mock_run.return_value = MagicMock(returncode=1)
        with pytest.raises(RuntimeError, match="exit code 1"):
            stage_verified_onnx_model(bundle_dir)

    # 3. _allow_uv_delegate=False re-raises ImportError without recursing
    with (
        patch("builtins.__import__", side_effect=fake_import),
        patch("scripts.prepare_offline.subprocess.run") as mock_run,
    ):
        with pytest.raises(ModuleNotFoundError, match="pydantic"):
            stage_verified_onnx_model(bundle_dir, _allow_uv_delegate=False)
        mock_run.assert_not_called()


def test_stage_verified_onnx_model_cold_cache_requires_ai_consent(tmp_path):
    """Cold-cache ONNX provisioning fails closed without accept_ai_consent and succeeds when granted."""
    from app.core.consent import is_ai_consent_granted
    from app.core.downloader import DownloadError
    from scripts.prepare_offline import stage_verified_onnx_model

    bundle_dir = tmp_path / "offline_bundle"
    bundle_dir.mkdir(parents=True)
    empty_default_cache = tmp_path / "empty_default_model_cache"

    # 1. Without accept_ai_consent: real provision_model_cli blocks with DownloadError
    with (
        patch(
            "app.core.downloader.resolve_default_model_dir",
            return_value=str(empty_default_cache),
        ),
        patch("app.core.downloader.run_background_download") as mock_bg,
        pytest.raises(DownloadError, match="--accept-ai-consent"),
    ):
        stage_verified_onnx_model(bundle_dir)

    mock_bg.assert_not_called()

    # 2. With accept_ai_consent=True: real provision_model_cli passes is_ai_consent_granted and runs download
    download_calls: list[object] = []

    def _fake_bg_download(*, url, model_dir, on_success=None, settings=None, **_kwargs):
        download_calls.append(settings)
        assert is_ai_consent_granted(settings) is True
        Path(model_dir).mkdir(parents=True, exist_ok=True)
        if on_success is not None:
            on_success()
        worker = MagicMock()
        worker.join.return_value = None
        return worker

    def _verify_after_download(path_str: str) -> bool:
        return bool(download_calls) and Path(path_str).is_dir()

    with (
        patch(
            "app.core.downloader.resolve_default_model_dir",
            return_value=str(empty_default_cache),
        ),
        patch(
            "app.core.downloader.verify_downloaded_model",
            side_effect=_verify_after_download,
        ),
        patch(
            "app.core.downloader.run_background_download",
            side_effect=_fake_bg_download,
        ) as mock_bg,
    ):
        result = stage_verified_onnx_model(bundle_dir, accept_ai_consent=True)

    assert result == bundle_dir / "model"
    mock_bg.assert_called_once()
    assert len(download_calls) == 1
    assert is_ai_consent_granted(download_calls[0]) is True


@patch(
    "scripts.prepare_offline.stage_verified_onnx_model",
    return_value=Path("offline_bundle/model"),
)
@patch("scripts.prepare_offline.subprocess.run")
@patch("scripts.prepare_offline.shutil.rmtree")
@patch("scripts.prepare_offline._create_deterministic_zip")
@patch("scripts.prepare_offline.Path.mkdir")
@patch("builtins.print")
def test_prepare_offline_cli_accept_ai_consent_flag_plumbed(
    mock_print, mock_mkdir, mock_archive, mock_rmtree, mock_run, mock_stage_model
):
    """CLI --accept-ai-consent flag is forwarded to stage_verified_onnx_model."""
    mock_requirements = _build_mock_requirements()

    for argv, expected_consent in (
        (["prepare_offline.py", "--cpu"], False),
        (["prepare_offline.py", "--cpu", "--accept-ai-consent"], True),
    ):
        mock_stage_model.reset_mock()
        with (
            patch("sys.argv", argv),
            patch("sys.exit", side_effect=SystemExit) as mock_exit,
            patch("pathlib.Path.exists", return_value=True),
            patch("builtins.open", create=True) as mock_open,
            patch("pathlib.Path.glob") as mock_glob,
        ):
            mock_file = MagicMock()
            mock_file.__enter__.return_value.read.return_value = mock_requirements
            mock_open.return_value = mock_file
            mock_glob.return_value = [
                _default_cpu_torch_wheel(),
                _default_app_wheel(),
            ]

            main()

            mock_exit.assert_not_called()
            mock_stage_model.assert_called_once_with(
                Path("offline_bundle"),
                model_source_dir=None,
                model_url=None,
                accept_ai_consent=expected_consent,
            )


def test_create_deterministic_zip_single_pass_sorted_and_atomic(tmp_path):
    """_create_deterministic_zip writes sorted, timestamp-normalized, byte-identical archives atomically."""
    import os
    import zipfile

    from scripts.install_offline import safe_extract_zip
    from scripts.prepare_offline import (
        NORMALIZED_ARCHIVE_DATE_TIME,
        NORMALIZED_ARCHIVE_EPOCH,
        _create_deterministic_zip,
    )

    bundle_dir = tmp_path / "offline_bundle"
    (bundle_dir / "wheels").mkdir(parents=True)
    (bundle_dir / "model").mkdir(parents=True)

    f_reqs = bundle_dir / "requirements.txt"
    f_wheel = bundle_dir / "wheels" / "z_pkg-1.0.0-py3-none-any.whl"
    f_model = bundle_dir / "model" / "config.json"
    f_reqs.write_text("pkg==1.0.0\n", encoding="utf-8")
    f_wheel.write_bytes(b"wheel-payload")
    f_model.write_text("{}", encoding="utf-8")

    os.utime(f_reqs, (1710000111, 1710000111))
    os.utime(f_wheel, (1710000222, 1710000222))
    os.utime(f_model, (1710000333, 1710000333))

    zip_a = tmp_path / "bundle_a.zip"
    _create_deterministic_zip(bundle_dir, zip_a)
    assert zip_a.is_file()
    assert not zip_a.with_suffix(".zip.tmp").exists()
    assert int(zip_a.stat().st_mtime) == NORMALIZED_ARCHIVE_EPOCH

    with zipfile.ZipFile(zip_a, "r") as zf:
        names = zf.namelist()
        assert names == sorted(names)
        assert "requirements.txt" in names
        assert "wheels/z_pkg-1.0.0-py3-none-any.whl" in names
        assert "model/config.json" in names
        for info in zf.infolist():
            assert info.date_time == NORMALIZED_ARCHIVE_DATE_TIME

    # Mutating source mtimes must still yield byte-for-byte identical archives
    os.utime(f_reqs, (1720000444, 1720000444))
    os.utime(f_wheel, (1720000555, 1720000555))
    zip_b = tmp_path / "bundle_b.zip"
    _create_deterministic_zip(bundle_dir, zip_b)
    assert zip_a.read_bytes() == zip_b.read_bytes()

    # Round-trip extraction via safe_extract_zip preserves content and normalized mtime
    extracted = tmp_path / "extracted"
    safe_extract_zip(zip_a, extracted)
    extracted_wheel = extracted / "wheels" / "z_pkg-1.0.0-py3-none-any.whl"
    assert extracted_wheel.read_bytes() == b"wheel-payload"
    assert int(extracted_wheel.stat().st_mtime) == NORMALIZED_ARCHIVE_EPOCH

    # Atomic failure cleans up .zip.tmp without leaving a partial output archive
    zip_fail = tmp_path / "bundle_fail.zip"
    with (
        patch(
            "scripts.prepare_offline.shutil.copyfileobj",
            side_effect=OSError("disk full"),
        ),
        pytest.raises(OSError, match="disk full"),
    ):
        _create_deterministic_zip(bundle_dir, zip_fail)
    assert not zip_fail.exists()
    assert not zip_fail.with_suffix(".zip.tmp").exists()
