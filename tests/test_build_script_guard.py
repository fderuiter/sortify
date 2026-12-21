import os
import sys
from unittest.mock import MagicMock, patch

import pytest

from scripts.build import main

pytestmark = pytest.mark.cross_platform

mock_pyinstaller = MagicMock()
mock_pyinstaller_main = MagicMock()
mock_pyinstaller.__main__ = mock_pyinstaller_main


@pytest.fixture(autouse=True)
def _setup_pyinstaller_mock(monkeypatch, request):
    """Automatically mock PyInstaller for build execution tests unless disabled."""
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("CPU_BUILD", None)
        os.environ.pop("LITE_BUILD", None)
        if "no_pyinstaller" in request.node.name or "help" in request.node.name:
            monkeypatch.delitem(sys.modules, "PyInstaller", raising=False)
            monkeypatch.delitem(sys.modules, "PyInstaller.__main__", raising=False)
            yield
        else:
            monkeypatch.setitem(sys.modules, "PyInstaller", mock_pyinstaller)
            monkeypatch.setitem(
                sys.modules, "PyInstaller.__main__", mock_pyinstaller_main
            )
            yield


def test_build_script_lite_no_checks():
    """Verify that a lite build skips the heavy ML checks entirely."""
    mock_pyinstaller_main.run.reset_mock()
    with patch("sys.argv", ["build.py", "--lite"]):
        with (
            patch("importlib.util.find_spec") as mock_find_spec,
            patch("sys.exit", side_effect=SystemExit) as mock_exit,
        ):
            # Setup sqlcipher3 mock so it passes
            mock_spec = MagicMock()
            mock_spec.submodule_search_locations = ["/some/path"]
            mock_find_spec.return_value = mock_spec

            main()

            # Since lite is enabled, we should NOT have searched for 'torch'
            # Let's verify that 'torch' is not checked.
            checked_modules = [call.args[0] for call in mock_find_spec.call_args_list]
            assert "torch" not in checked_modules
            mock_exit.assert_not_called()
            mock_pyinstaller_main.run.assert_called_once_with(
                ["smart-autosorter.spec", "--noconfirm", "--clean"]
            )


def test_build_script_standard_all_present():
    """Verify that a standard build passes if all ML packages are present."""
    mock_pyinstaller_main.run.reset_mock()
    with patch("sys.argv", ["build.py"]):
        with (
            patch("importlib.util.find_spec") as mock_find_spec,
            patch("sys.exit", side_effect=SystemExit) as mock_exit,
            patch("scripts.build.download_and_prepare_weights") as mock_download,
            patch("scripts.build.verify_scientific_binaries") as mock_verify_sci,
        ):
            # All find_spec calls return a valid spec
            mock_spec = MagicMock()
            mock_spec.submodule_search_locations = ["/some/path"]
            mock_find_spec.return_value = mock_spec

            main()

            # Let's verify that 'torch', 'scipy', and other ML libraries were checked
            checked_modules = [call.args[0] for call in mock_find_spec.call_args_list]
            assert "torch" in checked_modules
            assert "scipy" in checked_modules
            assert "sklearn" in checked_modules
            assert "llama_cpp" in checked_modules

            mock_exit.assert_not_called()
            mock_download.assert_called_once()
            mock_pyinstaller_main.run.assert_called_once_with(
                ["smart-autosorter.spec", "--noconfirm", "--clean"]
            )


def test_build_script_standard_missing_package():
    """Verify that a standard build fails and prints missing package if any ML package is missing."""
    mock_pyinstaller_main.run.reset_mock()
    with patch("sys.argv", ["build.py"]):
        with (
            patch("importlib.util.find_spec") as mock_find_spec,
            patch("sys.exit", side_effect=SystemExit) as mock_exit,
            patch("builtins.print") as mock_print,
        ):

            def mock_find(name):
                # Mock torch as missing, but others as present
                if name == "torch":
                    return None
                mock_spec = MagicMock()
                mock_spec.submodule_search_locations = ["/some/path"]
                return mock_spec

            mock_find_spec.side_effect = mock_find

            with pytest.raises(SystemExit):
                main()

            # It should have called sys.exit(1) due to missing PyTorch
            mock_exit.assert_called_once_with(1)
            mock_pyinstaller_main.run.assert_not_called()

            # Check if it printed the missing package name
            printed_messages = "".join(
                [call.args[0] for call in mock_print.call_args_list]
            )
            assert "PyTorch" in printed_messages


def test_build_script_cpu_profile_success():
    """Verify that a CPU build passes if PyTorch is indeed CPU-only."""
    import os

    mock_pyinstaller_main.run.reset_mock()
    with patch("sys.argv", ["build.py", "--cpu"]):
        with (
            patch("importlib.util.find_spec") as mock_find_spec,
            patch("sys.exit", side_effect=SystemExit) as mock_exit,
            patch("scripts.build.download_and_prepare_weights") as mock_download,
            patch("os.path.exists", return_value=True),
            patch("scripts.build.bundle_license"),
            patch(
                "os.walk",
                return_value=[
                    ("dist/smart-autosorter", [], []),
                    ("dist/smart-autosorter/scipy", [], ["_sparsetools.so"]),
                ],
            ),  # No GPU binaries
        ):
            # Setup sqlcipher3 and torch mock
            mock_spec = MagicMock()
            mock_spec.submodule_search_locations = ["/some/path"]
            mock_find_spec.return_value = mock_spec

            # Mock torch module
            mock_torch = MagicMock()
            if sys.platform in ("win32", "linux"):
                mock_torch.__version__ = "2.1.2+cpu"
            else:  # darwin
                mock_torch.__version__ = "2.1.2"
                mock_torch.cuda.is_available.return_value = False

            with patch.dict("sys.modules", {"torch": mock_torch}):
                main()

                # Verify that CPU_BUILD env var is set
                assert os.environ.get("CPU_BUILD") == "1"

                mock_exit.assert_not_called()
                mock_download.assert_called_once()
                mock_pyinstaller_main.run.assert_called_once_with(
                    ["smart-autosorter.spec", "--noconfirm", "--clean"]
                )


def test_build_script_cpu_profile_failure_cuda():
    """Verify that a CPU build fails if PyTorch is CUDA-enabled."""
    mock_pyinstaller_main.run.reset_mock()
    with patch("sys.argv", ["build.py", "--cpu"]):
        with (
            patch("importlib.util.find_spec") as mock_find_spec,
            patch("sys.exit", side_effect=SystemExit) as mock_exit,
            patch("builtins.print") as mock_print,
        ):
            # Setup sqlcipher3 and torch mock
            mock_spec = MagicMock()
            mock_spec.submodule_search_locations = ["/some/path"]
            mock_find_spec.return_value = mock_spec

            # Mock torch module
            mock_torch = MagicMock()
            if sys.platform in ("win32", "linux"):
                mock_torch.__version__ = "2.1.2+cu121"
            else:  # darwin
                mock_torch.__version__ = "2.1.2"
                mock_torch.cuda.is_available.return_value = True

            with patch.dict("sys.modules", {"torch": mock_torch}):
                with pytest.raises(SystemExit):
                    main()

                mock_exit.assert_called_once_with(1)
                # Check printed error messages
                printed_messages = "".join(
                    [call.args[0] for call in mock_print.call_args_list if call.args]
                )
                assert "Non-CPU PyTorch detected" in printed_messages


def test_build_script_cpu_profile_scan_fails_if_gpu_binaries_exist():
    """Verify that post-build scan fails if GPU binaries are found."""
    mock_pyinstaller_main.run.reset_mock()
    with patch("sys.argv", ["build.py", "--cpu"]):
        with (
            patch("importlib.util.find_spec") as mock_find_spec,
            patch("sys.exit", side_effect=SystemExit) as mock_exit,
            patch("scripts.build.download_and_prepare_weights") as mock_download,
            patch("os.path.exists", return_value=True),
            patch("scripts.build.bundle_license"),
            patch(
                "os.walk",
                return_value=[
                    ("dist/smart-autosorter", [], ["libcudart.so"]),
                    ("dist/smart-autosorter/scipy", [], ["_sparsetools.so"]),
                ],
            ),
            patch("builtins.print") as mock_print,
        ):
            # Setup sqlcipher3 and torch mock
            mock_spec = MagicMock()
            mock_spec.submodule_search_locations = ["/some/path"]
            mock_find_spec.return_value = mock_spec

            # Mock torch module
            mock_torch = MagicMock()
            if sys.platform in ("win32", "linux"):
                mock_torch.__version__ = "2.1.2+cpu"
            else:  # darwin
                mock_torch.__version__ = "2.1.2"
                mock_torch.cuda.is_available.return_value = False

            with patch.dict("sys.modules", {"torch": mock_torch}):
                with pytest.raises(SystemExit):
                    main()

                mock_exit.assert_called_once_with(1)
                printed_messages = "".join(
                    [call.args[0] for call in mock_print.call_args_list if call.args]
                )
                assert (
                    "Standalone bundle contains GPU/CUDA/cuDNN binaries"
                    in printed_messages
                )


@pytest.mark.parametrize(
    "gpu_binary",
    [
        "libcudart.so",
        "libcudart.3eda8113.so.13",
        "cudart64_12.dll",
        "libdevice.10.bc",
    ],
)
def test_build_script_cpu_profile_rejects_binary_and_bitcode_gpu_files(gpu_binary):
    """Verify that --cpu rejects .so, versioned .so., .dll, and .bc GPU binaries."""
    mock_pyinstaller_main.run.reset_mock()
    with patch("sys.argv", ["build.py", "--cpu"]):
        with (
            patch("importlib.util.find_spec") as mock_find_spec,
            patch("sys.exit", side_effect=SystemExit) as mock_exit,
            patch("scripts.build.download_and_prepare_weights"),
            patch("os.path.exists", return_value=True),
            patch("scripts.build.bundle_license"),
            patch(
                "os.walk",
                return_value=[
                    ("dist/smart-autosorter/_internal/torch/lib", [], [gpu_binary]),
                    ("dist/smart-autosorter/scipy", [], ["_sparsetools.so"]),
                ],
            ),
            patch("builtins.print") as mock_print,
        ):
            mock_spec = MagicMock()
            mock_spec.submodule_search_locations = ["/some/path"]
            mock_find_spec.return_value = mock_spec

            mock_torch = MagicMock()
            if sys.platform in ("win32", "linux"):
                mock_torch.__version__ = "2.15.0+cpu"
            else:
                mock_torch.__version__ = "2.15.0"
                mock_torch.cuda.is_available.return_value = False

            with patch.dict("sys.modules", {"torch": mock_torch}):
                with pytest.raises(SystemExit):
                    main()

                mock_exit.assert_called_once_with(1)
                printed_messages = "".join(
                    [call.args[0] for call in mock_print.call_args_list if call.args]
                )
                assert (
                    "Standalone bundle contains GPU/CUDA/cuDNN binaries"
                    in printed_messages
                )
                assert gpu_binary in printed_messages


def test_build_script_cpu_profile_ignores_stubs_headers_and_sources():
    """Verify that --cpu ignores .pyi, .h, .cpp, and .cu files with GPU terms in their names."""
    mock_pyinstaller_main.run.reset_mock()
    with patch("sys.argv", ["build.py", "--cpu"]):
        with (
            patch("importlib.util.find_spec") as mock_find_spec,
            patch("sys.exit", side_effect=SystemExit) as mock_exit,
            patch("scripts.build.download_and_prepare_weights"),
            patch("os.path.exists", return_value=True),
            patch("scripts.build.bundle_license"),
            patch(
                "os.walk",
                return_value=[
                    (
                        "dist/smart-autosorter/_internal/torch",
                        [],
                        [
                            "_cuda.pyi",
                            "cuda_graphs.py",
                            "cuda_runtime.h",
                            "cudnn_ops.cpp",
                            "cuda_kernels.cu",
                            "cuda_fp16.cuh",
                        ],
                    ),
                    ("dist/smart-autosorter/scipy", [], ["_sparsetools.so"]),
                ],
            ),
            patch("builtins.print") as mock_print,
        ):
            mock_spec = MagicMock()
            mock_spec.submodule_search_locations = ["/some/path"]
            mock_find_spec.return_value = mock_spec

            mock_torch = MagicMock()
            if sys.platform in ("win32", "linux"):
                mock_torch.__version__ = "2.15.0+cpu"
            else:
                mock_torch.__version__ = "2.15.0"
                mock_torch.cuda.is_available.return_value = False

            with patch.dict("sys.modules", {"torch": mock_torch}):
                main()

                mock_exit.assert_not_called()
                printed_messages = "".join(
                    [call.args[0] for call in mock_print.call_args_list if call.args]
                )
                assert (
                    "Validation passed: No GPU/CUDA/cuDNN binaries found"
                    in printed_messages
                )


def test_spec_cpu_build_excludes_nvidia_and_triton():
    """Verify smart-autosorter.spec adds nvidia and triton to excludes when CPU_BUILD equals 1."""
    import os

    spec_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "smart-autosorter.spec"
    )
    with open(spec_path, encoding="utf-8") as f:
        spec_content = f.read()

    mock_globals = {
        "Analysis": MagicMock(),
        "PYZ": MagicMock(),
        "EXE": MagicMock(),
        "COLLECT": MagicMock(),
        "__file__": spec_path,
    }
    mock_hooks = MagicMock()
    mock_hooks.collect_all.return_value = ([], [], [])
    mock_hooks.collect_data_files.return_value = []
    mock_hooks.copy_metadata.return_value = [
        ("/sp/torch-2.15.0+cpu.dist-info", "torch-2.15.0+cpu.dist-info"),
        (
            "/sp/nvidia_cuda_runtime_cu12-12.4.127.dist-info",
            "nvidia_cuda_runtime_cu12-12.4.127.dist-info",
        ),
        ("/sp/triton-3.2.0.dist-info", "triton-3.2.0.dist-info"),
    ]

    with (
        patch.dict("os.environ", {"LITE_BUILD": "0", "CPU_BUILD": "1"}),
        patch.dict(
            sys.modules,
            {
                "PyInstaller": MagicMock(),
                "PyInstaller.utils": MagicMock(),
                "PyInstaller.utils.hooks": mock_hooks,
            },
        ),
    ):
        exec(spec_content, mock_globals)
        analysis_kwargs = mock_globals["Analysis"].call_args.kwargs
        excludes = analysis_kwargs.get("excludes", [])
        assert "nvidia" in excludes
        assert "triton" in excludes
        assert "torch" not in excludes
        assert "torch" in mock_globals["ml_packages"]
        datas_dests = {dest for _, dest in analysis_kwargs.get("datas", [])}
        assert "torch-2.15.0+cpu.dist-info" in datas_dests
        assert "nvidia_cuda_runtime_cu12-12.4.127.dist-info" not in datas_dests
        assert "triton-3.2.0.dist-info" not in datas_dests


@pytest.mark.parametrize(
    ("lite_build", "cpu_build"),
    [
        ("0", "0"),
        ("0", "1"),
        ("1", "0"),
    ],
)
def test_spec_pyinstaller_v6_api_contract(tmp_path, lite_build, cpu_build):
    """Verify smart-autosorter.spec uses PyInstaller 6 signatures without legacy cipher, WinSxS, or zipped-egg args."""
    import ast
    import os
    from types import SimpleNamespace

    spec_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "smart-autosorter.spec"
    )
    with open(spec_path, encoding="utf-8") as f:
        spec_content = f.read()

    tree = ast.parse(spec_content, filename=spec_path)
    identifiers = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    keyword_args = {
        node.arg
        for node in ast.walk(tree)
        if isinstance(node, ast.keyword) and node.arg is not None
    }
    attributes = {
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    }

    assert "block_cipher" not in identifiers
    assert not (
        {"cipher", "win_no_prefer_redirects", "win_private_assemblies"} & keyword_args
    )
    assert not ({"zipfiles", "zipped_data"} & attributes)
    assert "a.zipfiles" not in spec_content

    pure_entries = [("app.main", "/src/app/main.py", "PYMODULE")]
    scripts_entries = [("main", "/src/app/main.py", "PYSOURCE")]
    raw_binaries = [("pkg\\bin\\helper.so", "/src/pkg/bin/helper.so", "BINARY")]
    raw_datas = [("pkg\\data\\config.json", "/src/pkg/data/config.json", "DATA")]

    # SimpleNamespace intentionally omits zipfiles and zipped_data so any legacy
    # attribute lookup raises AttributeError instead of returning a MagicMock.
    analysis_output = SimpleNamespace(
        pure=pure_entries,
        scripts=scripts_entries,
        binaries=raw_binaries,
        datas=raw_datas,
    )
    pyz_sentinel = object()
    exe_sentinel = object()

    mock_analysis = MagicMock(return_value=analysis_output)
    mock_pyz = MagicMock(return_value=pyz_sentinel)
    mock_exe = MagicMock(return_value=exe_sentinel)
    mock_collect = MagicMock()

    mock_globals: dict[str, object] = {
        "Analysis": mock_analysis,
        "PYZ": mock_pyz,
        "EXE": mock_exe,
        "COLLECT": mock_collect,
        "workpath": str(tmp_path / "work"),
        "__file__": spec_path,
    }
    mock_hooks = MagicMock()
    mock_hooks.collect_all.return_value = ([], [], [])
    mock_hooks.collect_data_files.return_value = []
    mock_hooks.copy_metadata.return_value = []

    with (
        patch.dict(
            "os.environ",
            {"LITE_BUILD": lite_build, "CPU_BUILD": cpu_build},
        ),
        patch.dict(
            sys.modules,
            {
                "PyInstaller": MagicMock(),
                "PyInstaller.utils": MagicMock(),
                "PyInstaller.utils.hooks": mock_hooks,
            },
        ),
    ):
        exec(spec_content, mock_globals)

    assert "block_cipher" not in mock_globals

    assert mock_analysis.call_args is not None
    analysis_kwargs = mock_analysis.call_args.kwargs
    for retired_kw in ("cipher", "win_no_prefer_redirects", "win_private_assemblies"):
        assert retired_kw not in analysis_kwargs

    assert mock_pyz.call_args is not None
    assert mock_pyz.call_args.args == (pure_entries,)
    assert mock_pyz.call_args.kwargs == {}

    assert mock_exe.call_args is not None
    assert mock_exe.call_args.args == (pyz_sentinel, scripts_entries, [])

    expected_binaries = [("pkg/bin/helper.so", "/src/pkg/bin/helper.so", "BINARY")]
    expected_datas = [("pkg/data/config.json", "/src/pkg/data/config.json", "DATA")]
    assert analysis_output.binaries == expected_binaries
    assert analysis_output.datas == expected_datas

    assert mock_collect.call_args is not None
    assert mock_collect.call_args.args == (
        exe_sentinel,
        expected_binaries,
        expected_datas,
    )
    assert mock_globals["exe_cli"] is exe_sentinel


def test_build_script_target_verification_missing_executable(tmp_path):
    """Verify that build fails if dist directory exists but is missing target executable."""
    import os

    dist_dir = tmp_path / "dist" / "smart-autosorter"
    dist_dir.mkdir(parents=True, exist_ok=True)
    # dist_dir exists but smart-autosorter is missing
    exe_ext = ".exe" if sys.platform == "win32" else ""

    original_cwd = os.getcwd()
    os.chdir(tmp_path)

    mock_pyinstaller_main.run.reset_mock()
    try:
        with patch("sys.argv", ["build.py", "--lite"]):
            with (
                patch("importlib.util.find_spec") as mock_find_spec,
                patch("sys.exit", side_effect=SystemExit) as mock_exit,
                patch("builtins.print") as mock_print,
            ):
                mock_spec = MagicMock()
                mock_spec.submodule_search_locations = ["/some/path"]
                mock_find_spec.return_value = mock_spec

                with pytest.raises(SystemExit):
                    main()

                mock_exit.assert_called_once_with(1)
                printed_messages = "".join(
                    [call.args[0] for call in mock_print.call_args_list if call.args]
                )
                assert "Missing expected executable target" in printed_messages
                assert f"smart-autosorter{exe_ext}" in printed_messages
    finally:
        os.chdir(original_cwd)


def test_build_script_target_verification_success(tmp_path):
    """Verify that build passes when executable target exists."""
    import os

    dist_dir = tmp_path / "dist" / "smart-autosorter"
    dist_dir.mkdir(parents=True, exist_ok=True)
    exe_ext = ".exe" if sys.platform == "win32" else ""
    (dist_dir / f"smart-autosorter{exe_ext}").write_text("mock_cli")
    (tmp_path / "LICENSE").write_text("GNU GENERAL PUBLIC LICENSE\n")

    # Populate mock documentation assets in the bundle dist directory
    docs_dist = dist_dir / "docs"
    docs_dist.mkdir(parents=True, exist_ok=True)
    for doc in (
        "user_guide.md",
        "admin_guide.md",
        "architecture.md",
        "troubleshooting.md",
        "keyboard_shortcuts.md",
    ):
        (docs_dist / doc).write_text(f"# {doc}\n")
    diagrams_dist = docs_dist / "assets" / "diagrams"
    diagrams_dist.mkdir(parents=True, exist_ok=True)
    (diagrams_dist / "user_guide_setup_wizard.svg").write_text("<svg></svg>")

    original_cwd = os.getcwd()
    os.chdir(tmp_path)

    mock_pyinstaller_main.run.reset_mock()
    try:
        with patch("sys.argv", ["build.py", "--lite"]):
            with (
                patch("importlib.util.find_spec") as mock_find_spec,
                patch("sys.exit", side_effect=SystemExit) as mock_exit,
                patch("builtins.print") as mock_print,
                patch(
                    "scripts.verify_pe_dependencies.verify_pe_dependencies",
                    return_value=(True, []),
                ) as mock_verify_pe,
            ):
                mock_spec = MagicMock()
                mock_spec.submodule_search_locations = ["/some/path"]
                mock_find_spec.return_value = mock_spec

                main()

                mock_exit.assert_not_called()
                if sys.platform == "win32":
                    mock_verify_pe.assert_called_once()
                printed_messages = "".join(
                    [call.args[0] for call in mock_print.call_args_list if call.args]
                )
                assert "Verification passed" in printed_messages
                assert not (dist_dir / "smart-autosorter.desktop").exists()
                assert (dist_dir / "LICENSE").exists()
    finally:
        os.chdir(original_cwd)


def test_package_sidecar_models(tmp_path):
    """Verify package_sidecar_models writes sorted POSIX entries with normalized ZipInfo and excludes non-model files."""
    import os
    import zipfile

    from scripts.build import package_sidecar_models
    from scripts.prepare_offline import NORMALIZED_ARCHIVE_DATE_TIME

    offline_bundle = tmp_path / "offline_bundle"
    model_dir = offline_bundle / "model"
    easyocr_dir = offline_bundle / "easyocr"
    wheels_dir = offline_bundle / "wheels"
    model_dir.mkdir(parents=True)
    easyocr_dir.mkdir(parents=True)
    wheels_dir.mkdir(parents=True)

    (model_dir / "model.onnx").write_text("onnx_data", encoding="utf-8")
    (model_dir / "config.json").write_text("{}", encoding="utf-8")
    (easyocr_dir / "english_g2.pth").write_text("pth_data", encoding="utf-8")

    # Non-model files in offline_bundle that must be excluded
    (offline_bundle / "requirements.txt").write_text("numpy==2.0.0\n", encoding="utf-8")
    (offline_bundle / "app_wheel.txt").write_text(
        "smart-autosorter==0.1.0\n", encoding="utf-8"
    )
    (wheels_dir / "smart_autosorter-0.1.0-py3-none-any.whl").write_bytes(b"wheel_bytes")
    (model_dir / "unverified_extra.bin").write_bytes(b"untracked")

    original_cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        package_sidecar_models()

        zip_path = tmp_path / "dist" / "smart-autosorter-models.zip"
        root_zip = tmp_path / "smart-autosorter-models.zip"
        assert zip_path.exists()
        assert not root_zip.exists()

        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            assert names == [
                "easyocr/english_g2.pth",
                "model/config.json",
                "model/model.onnx",
            ]
            for info in zf.infolist():
                assert info.date_time == NORMALIZED_ARCHIVE_DATE_TIME
                assert info.create_system == 3
                assert info.external_attr == (0o644 << 16)
                assert info.compress_type == zipfile.ZIP_DEFLATED
            assert zf.read("model/model.onnx") == b"onnx_data"
            assert zf.read("easyocr/english_g2.pth") == b"pth_data"
    finally:
        os.chdir(original_cwd)


def test_package_sidecar_models_identical_digests_across_timestamps(
    tmp_path, monkeypatch
):
    """Verify package_sidecar_models produces byte-identical archives regardless of file mtimes."""
    import hashlib
    import os

    from scripts.build import package_sidecar_models

    digests = []
    for run_name, mtime in (("run_a", 1_609_459_200), ("run_b", 1_798_761_600)):
        workspace = tmp_path / run_name
        model_dir = workspace / "offline_bundle" / "model"
        easyocr_dir = workspace / "offline_bundle" / "easyocr"
        model_dir.mkdir(parents=True)
        easyocr_dir.mkdir(parents=True)

        onnx_file = model_dir / "model.onnx"
        pth_file = easyocr_dir / "craft_mlt_25k.pth"
        req_file = workspace / "offline_bundle" / "requirements.txt"

        onnx_file.write_bytes(b"deterministic-onnx-weights" * 128)
        pth_file.write_bytes(b"deterministic-easyocr-weights" * 128)
        req_file.write_text(f"# timestamp {mtime}\n", encoding="utf-8")

        os.utime(onnx_file, (mtime, mtime))
        os.utime(pth_file, (mtime + 3600, mtime + 3600))
        os.utime(req_file, (mtime + 7200, mtime + 7200))

        monkeypatch.chdir(workspace)
        package_sidecar_models()

        zip_bytes = (workspace / "dist" / "smart-autosorter-models.zip").read_bytes()
        digests.append(hashlib.sha256(zip_bytes).hexdigest())

    assert digests[0] == digests[1]


def test_package_sidecar_models_skips_when_only_requirements_or_empty(
    tmp_path, monkeypatch, capsys
):
    """Verify package_sidecar_models logs a warning and skips archive creation when no verified models exist."""
    from scripts.build import package_sidecar_models

    # Case 1: offline_bundle contains only tracked requirements.txt, app_wheel.txt, and wheels/
    req_only = tmp_path / "req_only"
    bundle = req_only / "offline_bundle"
    (bundle / "wheels").mkdir(parents=True)
    (bundle / "requirements.txt").write_text("numpy==2.0.0\n", encoding="utf-8")
    (bundle / "app_wheel.txt").write_text("smart-autosorter==0.1.0\n", encoding="utf-8")
    (bundle / "wheels" / "dummy.whl").write_bytes(b"wheel")

    monkeypatch.chdir(req_only)
    package_sidecar_models()
    out_req_only = capsys.readouterr().out
    assert "Warning:" in out_req_only
    assert "Skipping sidecar packaging" in out_req_only
    assert not (req_only / "dist" / "smart-autosorter-models.zip").exists()

    # Case 2: offline_bundle missing altogether
    missing_dir = tmp_path / "missing"
    missing_dir.mkdir()
    monkeypatch.chdir(missing_dir)
    package_sidecar_models()
    out_missing = capsys.readouterr().out
    assert "Warning:" in out_missing
    assert "Skipping sidecar packaging" in out_missing
    assert not (missing_dir / "dist" / "smart-autosorter-models.zip").exists()


def test_package_sidecar_models_streams_in_fixed_chunks(tmp_path, monkeypatch):
    """Verify package_sidecar_models streams files into ZipFile in fixed chunks."""
    import shutil
    import zipfile
    from typing import Any

    from scripts.build import SIDECAR_STREAM_CHUNK_BYTES, package_sidecar_models

    model_dir = tmp_path / "offline_bundle" / "model"
    model_dir.mkdir(parents=True)
    payload = b"chunked-model-weight-" * 70000  # > 1 MiB
    (model_dir / "model.onnx").write_bytes(payload)

    observed_lengths: list[int] = []
    real_copyfileobj = shutil.copyfileobj

    def spy_copyfileobj(fsrc: Any, fdst: Any, length: int = 0) -> None:
        observed_lengths.append(length)
        real_copyfileobj(fsrc, fdst, length)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(shutil, "copyfileobj", spy_copyfileobj)
    package_sidecar_models()

    assert observed_lengths == [SIDECAR_STREAM_CHUNK_BYTES]
    with zipfile.ZipFile(tmp_path / "dist" / "smart-autosorter-models.zip", "r") as zf:
        assert zf.read("model/model.onnx") == payload


def test_package_sidecar_models_hydrates_without_unverified_files(
    tmp_path, monkeypatch
):
    """Verify archives produced by package_sidecar_models hydrate cleanly without extracting requirements.txt."""
    import hashlib
    from types import SimpleNamespace

    from app.core.offline_loader import OfflineModelLoader
    from app.core.shared_registry import SharedModelRegistry
    from scripts.build import PINNED_HASHES, package_sidecar_models

    bundle = tmp_path / "offline_bundle"
    model_dir = bundle / "model"
    easyocr_dir = bundle / "easyocr"
    model_dir.mkdir(parents=True)
    easyocr_dir.mkdir(parents=True)
    (bundle / "requirements.txt").write_text("numpy==2.0.0\n", encoding="utf-8")

    model_hashes: dict[str, str] = {}
    for fname in PINNED_HASHES["model_download"]:
        data = f"payload-{fname}".encode("utf-8")
        (model_dir / fname).write_bytes(data)
        model_hashes[fname] = hashlib.sha256(data).hexdigest()

    easyocr_hashes: dict[str, str] = {}
    for fname in PINNED_HASHES["easyocr"]:
        data = f"payload-{fname}".encode("utf-8")
        (easyocr_dir / fname).write_bytes(data)
        easyocr_hashes[fname] = hashlib.sha256(data).hexdigest()

    monkeypatch.chdir(tmp_path)
    package_sidecar_models()

    zip_path = tmp_path / "dist" / "smart-autosorter-models.zip"
    hydrated_dir = tmp_path / "hydrated_bundle"

    SharedModelRegistry._instance = None
    try:
        registry = SharedModelRegistry.get_instance()
        registry.register_expected_hashes("model_download", model_hashes)
        registry.register_expected_hashes("easyocr", easyocr_hashes)

        assert OfflineModelLoader.hydrate_sidecar_models(
            sidecar_zip_path=str(zip_path),
            target_dir=str(hydrated_dir),
            settings=SimpleNamespace(AI_CONSENT_GRANTED=True),
        )
        assert sorted(p.name for p in hydrated_dir.iterdir()) == ["easyocr", "model"]
        assert not (hydrated_dir / "requirements.txt").exists()
    finally:
        SharedModelRegistry._instance = None


def test_verify_scientific_binaries_success(tmp_path):
    """Verify verify_scientific_binaries returns True when SciPy package and binaries exist."""
    from scripts.build import verify_scientific_binaries

    dist_dir = tmp_path / "dist" / "smart-autosorter"
    scipy_dir = dist_dir / "scipy" / "sparse"
    scipy_dir.mkdir(parents=True, exist_ok=True)
    (scipy_dir / "_sparsetools.so").write_bytes(b"mock_so_data")

    res = verify_scientific_binaries(str(dist_dir))
    assert res is True


def test_verify_scientific_binaries_missing_dir(tmp_path):
    """Verify verify_scientific_binaries fails if SciPy directory is missing."""
    from scripts.build import verify_scientific_binaries

    dist_dir = tmp_path / "dist" / "smart-autosorter"
    dist_dir.mkdir(parents=True, exist_ok=True)

    with patch("sys.exit", side_effect=SystemExit) as mock_exit:
        with pytest.raises(SystemExit):
            verify_scientific_binaries(str(dist_dir))
        mock_exit.assert_called_once_with(1)


def test_verify_scientific_binaries_missing_binaries(tmp_path):
    """Verify verify_scientific_binaries fails if SciPy directory exists but contains no native C-extensions."""
    from scripts.build import verify_scientific_binaries

    dist_dir = tmp_path / "dist" / "smart-autosorter"
    scipy_dir = dist_dir / "scipy" / "sparse"
    scipy_dir.mkdir(parents=True, exist_ok=True)
    (scipy_dir / "__init__.py").write_text("print('hello')", encoding="utf-8")

    with patch("sys.exit", side_effect=SystemExit) as mock_exit:
        with pytest.raises(SystemExit):
            verify_scientific_binaries(str(dist_dir))
        mock_exit.assert_called_once_with(1)


def test_bundle_license_copies_license_into_bundle(tmp_path, monkeypatch):
    from scripts.build import bundle_license

    (tmp_path / "LICENSE").write_text("GNU GENERAL PUBLIC LICENSE\n", encoding="utf-8")
    bundle = tmp_path / "dist" / "smart-autosorter"
    bundle.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)

    bundle_license(str(bundle))

    assert (bundle / "LICENSE").read_text(encoding="utf-8").startswith("GNU GENERAL")


def test_bundle_license_fails_without_license(tmp_path, monkeypatch):
    from scripts.build import bundle_license

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    monkeypatch.chdir(tmp_path)

    with pytest.raises(SystemExit):
        bundle_license(str(bundle))
    assert not (bundle / "LICENSE").exists()


def test_verify_documentation_assets_success(tmp_path, monkeypatch):
    """Verify that verify_documentation_assets passes when all required docs and diagrams exist."""
    from scripts.build import verify_documentation_assets

    bundle = tmp_path / "dist" / "smart-autosorter"
    docs_dist = bundle / "docs"
    docs_dist.mkdir(parents=True, exist_ok=True)
    for doc in (
        "user_guide.md",
        "admin_guide.md",
        "architecture.md",
        "troubleshooting.md",
        "keyboard_shortcuts.md",
    ):
        (docs_dist / doc).write_text(f"# {doc}\n")

    # Create source diagrams and corresponding bundled diagrams
    src_diagrams = tmp_path / "docs" / "assets" / "diagrams"
    src_diagrams.mkdir(parents=True, exist_ok=True)
    (src_diagrams / "test_diagram.svg").write_text("<svg></svg>")

    dist_diagrams = docs_dist / "assets" / "diagrams"
    dist_diagrams.mkdir(parents=True, exist_ok=True)
    (dist_diagrams / "test_diagram.svg").write_text("<svg></svg>")

    monkeypatch.chdir(tmp_path)
    assert verify_documentation_assets(str(bundle)) is True


def test_verify_documentation_assets_internal_docs_success(tmp_path, monkeypatch):
    """Verify that verify_documentation_assets passes when docs are placed in _internal/docs."""
    from scripts.build import verify_documentation_assets

    bundle = tmp_path / "dist" / "smart-autosorter"
    docs_dist = bundle / "_internal" / "docs"
    docs_dist.mkdir(parents=True, exist_ok=True)
    for doc in (
        "user_guide.md",
        "admin_guide.md",
        "architecture.md",
        "troubleshooting.md",
        "keyboard_shortcuts.md",
    ):
        (docs_dist / doc).write_text(f"# {doc}\n")

    # Create source diagrams and corresponding bundled diagrams
    src_diagrams = tmp_path / "docs" / "assets" / "diagrams"
    src_diagrams.mkdir(parents=True, exist_ok=True)
    (src_diagrams / "test_diagram.svg").write_text("<svg></svg>")

    dist_diagrams = docs_dist / "assets" / "diagrams"
    dist_diagrams.mkdir(parents=True, exist_ok=True)
    (dist_diagrams / "test_diagram.svg").write_text("<svg></svg>")

    monkeypatch.chdir(tmp_path)
    assert verify_documentation_assets(str(bundle)) is True


def test_verify_documentation_assets_missing_docs_dir(tmp_path, monkeypatch):
    """Verify that verify_documentation_assets exits with code 1 if docs directory is missing."""
    from scripts.build import verify_documentation_assets

    bundle = tmp_path / "dist" / "smart-autosorter"
    bundle.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(tmp_path)

    with patch("sys.exit", side_effect=SystemExit) as mock_exit:
        with pytest.raises(SystemExit):
            verify_documentation_assets(str(bundle))
        mock_exit.assert_called_once_with(1)


def test_verify_documentation_assets_missing_required_md(tmp_path, monkeypatch):
    """Verify that verify_documentation_assets exits with code 1 if a required markdown guide is missing."""
    from scripts.build import verify_documentation_assets

    bundle = tmp_path / "dist" / "smart-autosorter"
    docs_dist = bundle / "docs"
    docs_dist.mkdir(parents=True, exist_ok=True)
    # Only populate some of the required docs
    for doc in ("user_guide.md", "admin_guide.md"):
        (docs_dist / doc).write_text(f"# {doc}\n")

    monkeypatch.chdir(tmp_path)

    with patch("sys.exit", side_effect=SystemExit) as mock_exit:
        with pytest.raises(SystemExit):
            verify_documentation_assets(str(bundle))
        mock_exit.assert_called_once_with(1)


def test_verify_documentation_assets_missing_diagrams(tmp_path, monkeypatch):
    """Verify that verify_documentation_assets exits with code 1 if source diagrams exist but missing in bundle."""
    from scripts.build import verify_documentation_assets

    bundle = tmp_path / "dist" / "smart-autosorter"
    docs_dist = bundle / "docs"
    docs_dist.mkdir(parents=True, exist_ok=True)
    for doc in (
        "user_guide.md",
        "admin_guide.md",
        "architecture.md",
        "troubleshooting.md",
        "keyboard_shortcuts.md",
    ):
        (docs_dist / doc).write_text(f"# {doc}\n")

    # Source has a diagram
    src_diagrams = tmp_path / "docs" / "assets" / "diagrams"
    src_diagrams.mkdir(parents=True, exist_ok=True)
    (src_diagrams / "required_flow.svg").write_text("<svg></svg>")

    monkeypatch.chdir(tmp_path)

    with patch("sys.exit", side_effect=SystemExit) as mock_exit:
        with pytest.raises(SystemExit):
            verify_documentation_assets(str(bundle))
        mock_exit.assert_called_once_with(1)


def test_verify_documentation_assets_empty_diagrams_graceful(tmp_path, monkeypatch):
    """Verify that verify_documentation_assets gracefully succeeds when source diagram directory is empty."""
    from scripts.build import verify_documentation_assets

    bundle = tmp_path / "dist" / "smart-autosorter"
    docs_dist = bundle / "docs"
    docs_dist.mkdir(parents=True, exist_ok=True)
    for doc in (
        "user_guide.md",
        "admin_guide.md",
        "architecture.md",
        "troubleshooting.md",
        "keyboard_shortcuts.md",
    ):
        (docs_dist / doc).write_text(f"# {doc}\n")

    # Source has empty diagram dir
    src_diagrams = tmp_path / "docs" / "assets" / "diagrams"
    src_diagrams.mkdir(parents=True, exist_ok=True)

    monkeypatch.chdir(tmp_path)
    assert verify_documentation_assets(str(bundle)) is True


def test_download_file_hash_verification_success(tmp_path):
    """Verify download_file succeeds when downloaded content matches expected_sha256."""
    import hashlib
    import io

    from scripts.build import download_file

    payload = b"trusted content payload"
    expected_hash = hashlib.sha256(payload).hexdigest()
    dest_path = tmp_path / "model" / "verified.bin"

    mock_response = MagicMock()
    mock_response.__enter__.return_value = io.BytesIO(payload)
    mock_response.__exit__.return_value = False

    with patch("urllib.request.urlopen", return_value=mock_response):
        download_file(
            "https://example.com/verified.bin",
            dest_path,
            expected_sha256=expected_hash,
        )

    assert dest_path.exists()
    assert dest_path.read_bytes() == payload


def test_download_file_hash_mismatch_cleans_up_and_raises(tmp_path):
    """Verify download_file removes partial/downloaded file and raises ValueError on hash mismatch."""
    import io

    from scripts.build import download_file

    payload = b"corrupted or tampered content"
    dest_path = tmp_path / "model" / "tampered.bin"

    mock_response = MagicMock()
    mock_response.__enter__.return_value = io.BytesIO(payload)
    mock_response.__exit__.return_value = False

    with patch("urllib.request.urlopen", return_value=mock_response):
        with patch("time.sleep"):
            with pytest.raises(ValueError, match="Hash mismatch"):
                download_file(
                    "https://example.com/tampered.bin",
                    dest_path,
                    max_retries=2,
                    expected_sha256="0000000000000000000000000000000000000000000000000000000000000000",
                )

    # Ensure the file was cleaned up and does not remain on disk
    assert not dest_path.exists()


def test_safe_extract_archive_success(tmp_path):
    """Verify safe_extract_archive correctly extracts safe archive members."""
    import zipfile

    from scripts.build import safe_extract_archive

    zip_path = tmp_path / "safe.zip"
    extract_dir = tmp_path / "extracted"

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("model.pth", b"safe model weights")
        zf.writestr("subdir/subfile.txt", b"sub content")

    safe_extract_archive(zip_path, extract_dir)

    assert (extract_dir / "model.pth").is_file()
    assert (extract_dir / "model.pth").read_bytes() == b"safe model weights"
    assert (extract_dir / "subdir" / "subfile.txt").is_file()


def test_safe_extract_archive_rejects_relative_traversal(tmp_path):
    """Verify safe_extract_archive rejects archives containing relative path traversal before extracting."""
    import zipfile

    from scripts.build import safe_extract_archive

    zip_path = tmp_path / "traversal.zip"
    extract_dir = tmp_path / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)
    outside_file = tmp_path / "escaped.txt"

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("../escaped.txt", b"malicious content")

    with pytest.raises(ValueError, match="traversal|escapes"):
        safe_extract_archive(zip_path, extract_dir)

    assert not outside_file.exists()
    assert not list(extract_dir.iterdir())


def test_safe_extract_archive_rejects_subpath_traversal(tmp_path):
    """Verify safe_extract_archive rejects archives with parent navigation inside subpath."""
    import zipfile

    from scripts.build import safe_extract_archive

    zip_path = tmp_path / "sub_traversal.zip"
    extract_dir = tmp_path / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("sub/../../escaped.txt", b"malicious content")

    with pytest.raises(ValueError, match="traversal|escapes"):
        safe_extract_archive(zip_path, extract_dir)

    assert not (tmp_path / "escaped.txt").exists()


def test_safe_extract_archive_rejects_absolute_path(tmp_path):
    """Verify safe_extract_archive rejects absolute path archive entries."""
    import zipfile

    from scripts.build import safe_extract_archive

    zip_path = tmp_path / "abs_path.zip"
    extract_dir = tmp_path / "extracted"
    extract_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("/evil_root.txt", b"malicious root content")

    with pytest.raises(ValueError, match="absolute|traversal"):
        safe_extract_archive(zip_path, extract_dir)


def test_download_and_prepare_weights_pinned_hashes_success(tmp_path, monkeypatch):
    """Verify download_and_prepare_weights succeeds and writes registry when all weights match pinned hashes."""
    from scripts.build import PINNED_HASHES, download_and_prepare_weights

    monkeypatch.chdir(tmp_path)

    model_dir = tmp_path / "offline_bundle" / "model"
    easyocr_dir = tmp_path / "offline_bundle" / "easyocr"
    model_dir.mkdir(parents=True)
    easyocr_dir.mkdir(parents=True)

    with (
        patch("scripts.build.package_sidecar_models") as mock_package,
        patch("scripts.build.resilient_file_hash") as mock_hash,
        patch(
            "scripts.build.download_file",
            side_effect=AssertionError("Unexpected live download_file call"),
        ) as mock_download,
    ):

        def fake_hash(path):
            name = path.name
            if name in PINNED_HASHES["model_download"]:
                return PINNED_HASHES["model_download"][name]
            if name in PINNED_HASHES["easyocr"]:
                return PINNED_HASHES["easyocr"][name]
            return "unknown"

        mock_hash.side_effect = fake_hash

        for fname in PINNED_HASHES["model_download"]:
            (model_dir / fname).write_text("data")
        for fname in PINNED_HASHES["easyocr"]:
            (easyocr_dir / fname).write_text("data")

        download_and_prepare_weights()

        mock_download.assert_not_called()
        mock_package.assert_called_once()
        hashes_registry_path = tmp_path / "app" / "core" / "hashes_registry.py"
        assert hashes_registry_path.exists()
        content = hashes_registry_path.read_text(encoding="utf-8")
        assert "HASHES =" in content
        assert "florence-2" not in content
        assert "easyocr" in content
        assert "model_download" in content


def test_download_and_prepare_weights_aborts_on_tampered_model(tmp_path, monkeypatch):
    """Verify download_and_prepare_weights raises ValueError and aborts if a file hash does not match pinned hash."""
    from scripts.build import PINNED_HASHES, download_and_prepare_weights

    monkeypatch.chdir(tmp_path)
    model_dir = tmp_path / "offline_bundle" / "model"
    easyocr_dir = tmp_path / "offline_bundle" / "easyocr"
    model_dir.mkdir(parents=True)
    easyocr_dir.mkdir(parents=True)

    for fname in PINNED_HASHES["model_download"]:
        (model_dir / fname).write_text("data")
    for fname in PINNED_HASHES["easyocr"]:
        (easyocr_dir / fname).write_text("data")

    def fake_download_file(url, dest, **kwargs):
        dest.write_text("stub model data", encoding="utf-8")

    with (
        patch("scripts.build.package_sidecar_models"),
        patch("scripts.build.resilient_file_hash") as mock_hash,
        patch(
            "scripts.build.download_file", side_effect=fake_download_file
        ) as mock_download,
    ):

        def fake_hash(path):
            if path.name == "model.onnx":
                return "corrupted_onnx_hash"
            name = path.name
            if name in PINNED_HASHES["model_download"]:
                return PINNED_HASHES["model_download"][name]
            if name in PINNED_HASHES["easyocr"]:
                return PINNED_HASHES["easyocr"][name]
            return "unknown"

        mock_hash.side_effect = fake_hash
        with pytest.raises(
            ValueError,
            match="Computed file hash does not match pinned registry hash",
        ):
            download_and_prepare_weights()

        mock_download.assert_called_once()
        assert mock_download.call_args.args[1].name == "model.onnx"
        assert (
            mock_download.call_args.args[1].resolve()
            == (model_dir / "model.onnx").resolve()
        )
        assert (
            mock_download.call_args.kwargs["expected_sha256"]
            == PINNED_HASHES["model_download"]["model.onnx"]
        )


def test_download_and_prepare_weights_rejects_tampered_cached_easyocr(
    tmp_path, monkeypatch
):
    """Verify download_and_prepare_weights rejects a tampered cache copy of easyocr weights."""
    from scripts.build import PINNED_HASHES, download_and_prepare_weights

    monkeypatch.chdir(tmp_path)
    home_cache = tmp_path / ".EasyOCR" / "model"
    home_cache.mkdir(parents=True)
    corrupted_cached = home_cache / "craft_mlt_25k.pth"
    corrupted_cached.write_text("tampered cached weights")

    model_dir = tmp_path / "offline_bundle" / "model"
    model_dir.mkdir(parents=True)
    for fname in PINNED_HASHES["model_download"]:
        (model_dir / fname).write_text("data")

    with (
        patch("pathlib.Path.home", return_value=tmp_path),
        patch("scripts.build.resilient_file_hash") as mock_hash,
        patch(
            "scripts.build.download_file",
            side_effect=AssertionError("Unexpected live download_file call"),
        ) as mock_download,
    ):

        def fake_hash(path):
            if path == corrupted_cached:
                return "bad_cache_hash"
            name = path.name
            if name in PINNED_HASHES["model_download"]:
                return PINNED_HASHES["model_download"][name]
            if name in PINNED_HASHES["easyocr"]:
                return PINNED_HASHES["easyocr"][name]
            return "unknown"

        mock_hash.side_effect = fake_hash
        with pytest.raises(ValueError, match="Cached asset hash mismatch"):
            download_and_prepare_weights()

        mock_download.assert_not_called()


def test_download_and_prepare_weights_cleans_up_on_corrupted_extracted_archive(
    tmp_path, monkeypatch
):
    """Verify that if an extracted archive produces a weight with mismatched hash, it cleans up and raises."""
    import zipfile

    from scripts.build import PINNED_HASHES, download_and_prepare_weights

    monkeypatch.chdir(tmp_path)
    model_dir = tmp_path / "offline_bundle" / "model"
    easyocr_dir = tmp_path / "offline_bundle" / "easyocr"
    model_dir.mkdir(parents=True)
    easyocr_dir.mkdir(parents=True)

    for fname in PINNED_HASHES["model_download"]:
        (model_dir / fname).write_text("data")

    def fake_download_file(url, dest_path, **kwargs):
        with zipfile.ZipFile(dest_path, "w") as zf:
            zf.writestr("craft_mlt_25k.pth", b"corrupted extracted data")

    with patch("scripts.build.download_file", side_effect=fake_download_file):
        with patch("scripts.build.resilient_file_hash") as mock_hash:

            def fake_hash(path):
                if path.name == "craft_mlt_25k.pth":
                    return "bad_extracted_hash"
                name = path.name
                if name in PINNED_HASHES["model_download"]:
                    return PINNED_HASHES["model_download"][name]
                if name in PINNED_HASHES["easyocr"]:
                    return PINNED_HASHES["easyocr"][name]
                return "unknown"

            mock_hash.side_effect = fake_hash
            with pytest.raises(ValueError, match="Extracted archive hash mismatch"):
                download_and_prepare_weights()

            assert not (easyocr_dir / "craft_mlt_25k.pth").exists()
            assert not (easyocr_dir / "craft_mlt_25k.pth.zip").exists()


def test_build_script_help_flag_displays_options_without_pyinstaller(
    capsys, monkeypatch
):
    """Verify that --help displays options without importing PyInstaller."""
    monkeypatch.delitem(sys.modules, "PyInstaller", raising=False)
    monkeypatch.delitem(sys.modules, "PyInstaller.__main__", raising=False)

    with patch("sys.argv", ["build.py", "--help"]):
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0

    captured = capsys.readouterr()
    assert "--cpu" in captured.out
    assert "--lite" in captured.out
    assert "PyInstaller" not in sys.modules
    assert "PyInstaller.__main__" not in sys.modules


def test_build_script_short_h_flag_displays_options_without_pyinstaller(
    capsys, monkeypatch
):
    """Verify that -h displays options without importing PyInstaller."""
    monkeypatch.delitem(sys.modules, "PyInstaller", raising=False)
    monkeypatch.delitem(sys.modules, "PyInstaller.__main__", raising=False)

    with patch("sys.argv", ["build.py", "-h"]):
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 0

    captured = capsys.readouterr()
    assert "--cpu" in captured.out
    assert "--lite" in captured.out
    assert "PyInstaller" not in sys.modules
    assert "PyInstaller.__main__" not in sys.modules


def test_build_script_unrecognized_argument_exits_code_2(capsys):
    """Verify that unrecognized command arguments output standard error and exit with status code 2."""
    with patch("sys.argv", ["build.py", "--unrecognized-flag"]):
        with pytest.raises(SystemExit) as exc_info:
            main()
        assert exc_info.value.code == 2

    captured = capsys.readouterr()
    assert "unrecognized arguments: --unrecognized-flag" in captured.err


def test_build_script_no_pyinstaller_installed_exits_with_hint(capsys, monkeypatch):
    """Verify that running a build without PyInstaller reports an installation hint and exits cleanly."""
    monkeypatch.delitem(sys.modules, "PyInstaller", raising=False)
    monkeypatch.delitem(sys.modules, "PyInstaller.__main__", raising=False)

    real_import = __import__

    def fake_import(name, *args, **kwargs):
        if name.startswith("PyInstaller"):
            raise ImportError(f"No module named '{name}'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", fake_import)

    with patch("sys.argv", ["build.py", "--lite"]):
        with (
            patch("importlib.util.find_spec") as mock_find_spec,
            patch("sys.exit", side_effect=SystemExit) as mock_exit,
            patch("builtins.print") as mock_print,
        ):
            mock_spec = MagicMock()
            mock_spec.submodule_search_locations = ["/some/path"]
            mock_find_spec.return_value = mock_spec

            with pytest.raises(SystemExit):
                main()

            mock_exit.assert_called_once_with(1)
            printed_messages = "".join(
                [call.args[0] for call in mock_print.call_args_list if call.args]
            )
            assert "PyInstaller is not installed" in printed_messages
            assert "Please install build dependencies" in printed_messages


def test_build_script_help_subprocess():
    """Verify that running 'build.py --help' via subprocess succeeds without build dependencies."""
    import subprocess

    res = subprocess.run(
        [sys.executable, "scripts/build.py", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0
    assert "--cpu" in res.stdout
    assert "--lite" in res.stdout
