import os
import sys
from unittest.mock import MagicMock, patch

import pytest

from app.core.extractor_strategies import ImageExtractor, XlsxExtractor
from app.core.verifier import is_ml_available

pytestmark = pytest.mark.cross_platform


def test_is_ml_available_true():
    with patch("builtins.__import__", return_value=MagicMock()):
        assert is_ml_available() is True


def test_is_ml_available_false():
    def mock_import(name, *args, **kwargs):
        if name in ("torch", "easyocr"):
            raise ImportError(f"No module named '{name}'")
        return MagicMock()

    with patch("builtins.__import__", side_effect=mock_import):
        assert is_ml_available() is False


def test_xlsx_extractor_fallback():
    extractor = XlsxExtractor()
    with patch("builtins.__import__", side_effect=ImportError):
        with pytest.raises(ImportError):
            extractor.extract("dummy.xlsx")


def test_image_extractor_fallback():
    from types import SimpleNamespace

    extractor = ImageExtractor()
    settings = SimpleNamespace(AI_CONSENT_GRANTED=True)
    with patch("app.core.extractor_strategies.get_ocr_reader", return_value=None):
        with patch("PIL.Image.open", return_value=MagicMock()):
            res = extractor.extract("dummy.png", settings=settings)
            assert res == "[STATUS:ERROR: Vision Model Offline]"


def test_spec_file_partitioning():
    """Verify that the smart-autosorter.spec file correctly partitions dynamic libraries and static files."""
    spec_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "smart-autosorter.spec"
    )
    assert os.path.exists(spec_path)

    with open(spec_path, encoding="utf-8") as f:
        spec_content = f.read()

    # We will mock the PyInstaller classes/functions that are globally available when running a spec file.
    mock_globals = {
        "Analysis": MagicMock(),
        "PYZ": MagicMock(),
        "EXE": MagicMock(),
        "COLLECT": MagicMock(),
        "__file__": spec_path,
    }

    # Let's mock importlib.util.find_spec to return a custom location for sqlcipher3
    # and mock os.walk to return a mix of .so, .dll, .dylib, and standard files (.py, .pyc, .txt).
    mock_sqlcipher_dir = os.path.abspath("/mock/sqlcipher3")

    mock_find_spec = MagicMock()
    mock_spec = MagicMock()
    mock_spec.submodule_search_locations = [mock_sqlcipher_dir]
    mock_find_spec.return_value = mock_spec

    def mock_walk_spec(top, *args, **kwargs):
        top_abs = os.path.abspath(top)
        top_str = top_abs.lower().replace("\\", "/")
        if "sqlcipher3" in top_str:
            return [
                (
                    os.path.abspath("/mock/sqlcipher3"),
                    [],
                    [
                        "__init__.py",
                        "_sqlite3.so",
                        "_sqlite3.dll",
                        "_sqlite3.dylib",
                        "_sqlite3.pyd",
                        "dbapi2.py",
                    ],
                ),
                (os.path.abspath("/mock/sqlcipher3/sub"), [], ["extra.so", "doc.txt"]),
            ]
        else:
            return []

    mock_hooks = MagicMock()
    mock_hooks.collect_all.return_value = ([], [], [])
    mock_hooks.collect_data_files.return_value = []

    real_exists = os.path.exists

    def mock_exists(path):
        if "binaries" in str(path).lower():
            return True
        try:
            return real_exists(path)
        except Exception:
            return False

    with (
        patch.dict("os.environ", {"LITE_BUILD": "0"}),
        patch("importlib.util.find_spec", mock_find_spec),
        patch("os.walk", side_effect=mock_walk_spec),
        patch("os.path.exists", side_effect=mock_exists),
        patch.dict(
            sys.modules,
            {
                "PyInstaller": MagicMock(),
                "PyInstaller.utils": MagicMock(),
                "PyInstaller.utils.hooks": mock_hooks,
            },
        ),
    ):
        # Execute the spec file in our mock global context
        exec(spec_content, mock_globals)

        # Verify scipy is in ml_packages
        assert "scipy" in mock_globals["ml_packages"]

        # Test asset pruning logic
        is_prunable = mock_globals["is_prunable_asset"]
        assert is_prunable("/some/path/to/pytorch/tests/test_module.py") is True
        assert is_prunable("/some/path/to/pytorch/include/ATen/ATen.h") is True
        assert is_prunable("/some/path/to/pytorch/model/weights.bin") is False
        assert is_prunable("/some/path/to/pytorch/checkpoint_step_100.pt") is False
        assert is_prunable("/some/path/to/pytorch/some_other_file.py") is False
        assert is_prunable("/some/path/to/scipy/sparse/_sparsetools.pyd") is False

        # Verify bundled documentation files and diagrams are preserved
        assert is_prunable("docs/user_guide.md") is False
        assert is_prunable("docs/admin_guide.md") is False
        assert is_prunable("docs/architecture.md") is False
        assert is_prunable("docs/troubleshooting.md") is False
        assert is_prunable("docs/keyboard_shortcuts.md") is False
        assert is_prunable("docs/assets/diagrams/user_guide_setup_wizard.svg") is False
        assert is_prunable("docs/assets/diagrams/core_architecture.svg") is False
        # Verify runtime .dist-info and .egg-info metadata (including .md/.rst license files) are preserved
        assert is_prunable("smart_autosorter-0.1.0.dist-info/METADATA") is False
        assert (
            is_prunable("numpy-2.5.5.dist-info/licenses/numpy/random/LICENSE.md")
            is False
        )
        assert is_prunable("openpyxl-3.1.5.dist-info/LICENCE.rst") is False
        assert is_prunable("pkg-1.0.egg-info/PKG-INFO") is False
        assert is_prunable("pkg-1.0.egg/EGG-INFO/AUTHORS.md") is False
        # Verify third-party package documentation and non-markdown/non-svg files are pruned
        assert is_prunable("site-packages/numpy/docs/index.md") is True
        assert is_prunable("/some/path/to/pytorch/docs/README.md") is True
        assert is_prunable("docs/assets/diagrams/user_guide_setup_wizard.mmd") is True
        assert is_prunable("docs/arbitrary_file.txt") is True

        # Now let's inspect the `datas` and `binaries` that were passed to `Analysis`
        # Analysis is called as Analysis(...)
        analysis_call = mock_globals["Analysis"].call_args
        assert analysis_call is not None

        # Check kwargs
        kwargs = analysis_call.kwargs
        datas_list = kwargs.get("datas", [])
        binaries_list = kwargs.get("binaries", [])

        # Filter lists to find elements starting with the mock path or target destination directory 'sqlcipher3'
        sqlcipher_datas = [item for item in datas_list if "sqlcipher3" in item[1]]
        sqlcipher_binaries = [item for item in binaries_list if "sqlcipher3" in item[1]]

        # Expected binaries:
        # _sqlite3.so -> sqlcipher3
        # _sqlite3.dll -> sqlcipher3
        # _sqlite3.dylib -> sqlcipher3
        # _sqlite3.pyd -> sqlcipher3
        # extra.so -> sqlcipher3/sub
        expected_binaries = {
            (os.path.join(mock_sqlcipher_dir, "_sqlite3.so"), "sqlcipher3"),
            (os.path.join(mock_sqlcipher_dir, "_sqlite3.dll"), "sqlcipher3"),
            (os.path.join(mock_sqlcipher_dir, "_sqlite3.dylib"), "sqlcipher3"),
            (os.path.join(mock_sqlcipher_dir, "_sqlite3.pyd"), "sqlcipher3"),
            (
                os.path.join(os.path.join(mock_sqlcipher_dir, "sub"), "extra.so"),
                os.path.join("sqlcipher3", "sub"),
            ),
        }

        # Expected datas:
        # __init__.py -> sqlcipher3
        # dbapi2.py -> sqlcipher3
        # doc.txt -> sqlcipher3/sub
        expected_datas = {
            (os.path.join(mock_sqlcipher_dir, "__init__.py"), "sqlcipher3"),
            (os.path.join(mock_sqlcipher_dir, "dbapi2.py"), "sqlcipher3"),
            (
                os.path.join(os.path.join(mock_sqlcipher_dir, "sub"), "doc.txt"),
                os.path.join("sqlcipher3", "sub"),
            ),
        }

        # Convert list of tuples to set for comparison (converting paths to match OS separator)
        actual_binaries = {
            (os.path.normpath(src), os.path.normpath(dst))
            for src, dst in sqlcipher_binaries
        }
        actual_datas = {
            (os.path.normpath(src), os.path.normpath(dst))
            for src, dst in sqlcipher_datas
        }

        normalized_expected_binaries = {
            (os.path.normpath(src), os.path.normpath(dst))
            for src, dst in expected_binaries
        }
        normalized_expected_datas = {
            (os.path.normpath(src), os.path.normpath(dst))
            for src, dst in expected_datas
        }

        assert (
            normalized_expected_binaries.issubset(actual_binaries)
            or normalized_expected_binaries == actual_binaries
        )
        assert (
            normalized_expected_datas.issubset(actual_datas)
            or normalized_expected_datas == actual_datas
        )


def test_is_standard_sqlite_binary():
    """Verify that is_standard_sqlite_binary correctly identifies and filters standard sqlite binaries while keeping the custom ones."""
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

    with patch.dict(
        sys.modules,
        {
            "PyInstaller": MagicMock(),
            "PyInstaller.utils": MagicMock(),
            "PyInstaller.utils.hooks": mock_hooks,
        },
    ):
        # Execute spec file to load its defined functions into mock_globals
        exec(spec_content, mock_globals)

    is_standard_sqlite_binary = mock_globals["is_standard_sqlite_binary"]

    # Verify virtualenv prefix support using mock prefixes to ensure platform independence
    fake_venv = os.path.abspath("fake_venv")
    fake_base = os.path.abspath("fake_base")
    with (
        patch("sys.prefix", fake_venv),
        patch("sys.base_prefix", fake_base),
        patch.dict(os.environ, {"VIRTUAL_ENV": fake_venv}),
    ):
        # These should be identified as standard/non-cryptographic and return True
        assert (
            is_standard_sqlite_binary("sqlite3.dll", "C:\\Python312\\DLLs\\sqlite3.dll")
            is True
        )
        assert (
            is_standard_sqlite_binary(
                "_sqlite3.pyd", "C:\\Python312\\DLLs\\_sqlite3.pyd"
            )
            is True
        )
        assert is_standard_sqlite_binary("sqlite3", "/usr/lib/libsqlite3.so") is True

        # These should NOT be identified as standard (because they come from the sqlcipher3 package) and return False
        assert (
            is_standard_sqlite_binary(
                "sqlite3.dll",
                "C:\\env\\.venv\\Lib\\site-packages\\sqlcipher3\\sqlite3.dll",
            )
            is False
        )
        assert (
            is_standard_sqlite_binary(
                "_sqlite3.pyd",
                "C:\\env\\.venv\\Lib\\site-packages\\sqlcipher3\\_sqlite3.pyd",
            )
            is False
        )
        assert (
            is_standard_sqlite_binary(
                "some_other_library.dll", "C:\\Python312\\DLLs\\some_other_library.dll"
            )
            is False
        )

        venv_path_win = os.path.join(fake_venv, "Library", "bin", "sqlite3.dll")
        venv_path_unix = os.path.join(fake_venv, "lib", "libsqlite3.so")
        assert is_standard_sqlite_binary("sqlite3.dll", venv_path_win) is False
        assert is_standard_sqlite_binary("sqlite3", venv_path_unix) is False

        base_path_win = os.path.join(fake_base, "DLLs", "sqlite3.dll")
        assert is_standard_sqlite_binary("sqlite3.dll", base_path_win) is True


def test_spec_file_cli_target_executable():
    """Verify smart-autosorter.spec defines exe_cli target correctly in COLLECT."""
    spec_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "smart-autosorter.spec"
    )
    assert os.path.exists(spec_path)

    with open(spec_path, encoding="utf-8") as f:
        spec_content = f.read()

    mock_exe = MagicMock()
    mock_collect = MagicMock()
    mock_globals = {
        "Analysis": MagicMock(),
        "PYZ": MagicMock(),
        "EXE": mock_exe,
        "COLLECT": mock_collect,
        "__file__": spec_path,
    }

    mock_hooks = MagicMock()
    mock_hooks.collect_all.return_value = ([], [], [])
    mock_hooks.collect_data_files.return_value = []

    with patch.dict(
        sys.modules,
        {
            "PyInstaller": MagicMock(),
            "PyInstaller.utils": MagicMock(),
            "PyInstaller.utils.hooks": mock_hooks,
        },
    ):
        exec(spec_content, mock_globals)

    assert "exe_cli" in mock_globals
    assert "exe_gui" not in mock_globals

    exe_calls = mock_exe.call_args_list
    assert len(exe_calls) >= 1

    exe_kwargs = [call.kwargs for call in exe_calls]
    names_and_consoles = [(kw.get("name"), kw.get("console")) for kw in exe_kwargs]

    assert ("smart-autosorter", True) in names_and_consoles
    assert ("smart-autosorter-gui", False) not in names_and_consoles

    assert mock_collect.called
    collect_args = mock_collect.call_args.args
    assert mock_globals["exe_cli"] in collect_args


def test_destination_path_normalization_and_assertion():
    """Verify that destination paths in the spec file are normalized to forward slashes
    and that inline assertions trigger a build failure when backslashes exist in destination paths."""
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
    mock_hooks.collect_all.return_value = (
        [("C:\\path\\file.dat", "pkg\\data")],
        [("C:\\path\\lib.dll", "pkg\\bin")],
        [],
    )
    mock_hooks.collect_data_files.return_value = [("C:\\path\\file.dat", "pkg\\data")]

    with patch.dict(
        sys.modules,
        {
            "PyInstaller": MagicMock(),
            "PyInstaller.utils": MagicMock(),
            "PyInstaller.utils.hooks": mock_hooks,
        },
    ):
        exec(spec_content, mock_globals)

    normalize_dest_path = mock_globals["normalize_dest_path"]
    normalize_collection = mock_globals["normalize_collection"]
    assert_no_backslashes_in_dest_paths = mock_globals[
        "assert_no_backslashes_in_dest_paths"
    ]

    # 1. Test normalize_dest_path
    assert normalize_dest_path("sqlcipher3\\sub") == "sqlcipher3/sub"
    assert (
        normalize_dest_path("app\\binaries\\windows\\sqlcipher3")
        == "app/binaries/windows/sqlcipher3"
    )
    assert normalize_dest_path("folder\\\\sub/") == "folder/sub"

    # 2. Test normalize_collection leaves host paths untouched while fixing dest paths
    raw_collection = [
        ("C:\\host\\system\\path\\db.dll", "sqlcipher3\\sub\\db.dll"),
        ("C:\\host\\system\\path\\lib.so", "app\\binaries\\linux"),
    ]
    norm_collection = normalize_collection(raw_collection)
    assert norm_collection[0] == (
        "C:\\host\\system\\path\\db.dll",
        "sqlcipher3/sub/db.dll",
    )
    assert norm_collection[1] == (
        "C:\\host\\system\\path\\lib.so",
        "app/binaries/linux",
    )

    # 3. Test inline assertion behavior
    # Valid collection with only forward slashes in dest paths
    valid_collection = [
        ("C:\\host\\path\\file.dll", "sqlcipher3/sqlite3.dll"),
        ("C:\\host\\path\\app.so", "app/binaries/linux/lib.so"),
    ]
    assert_no_backslashes_in_dest_paths(
        valid_collection, "valid_test", is_pre_analysis=True
    )

    # Invalid collection with backslash in dest path must raise ValueError
    invalid_collection = [
        ("C:\\host\\path\\file.dll", "sqlcipher3\\sqlite3.dll"),
    ]
    with pytest.raises(
        ValueError, match="Active backslashes detected in destination paths"
    ):
        assert_no_backslashes_in_dest_paths(
            invalid_collection, "invalid_test", is_pre_analysis=True
        )

    # 4. Check Analysis arguments from spec execution to ensure no destination paths contain backslashes
    analysis_call = mock_globals["Analysis"].call_args
    assert analysis_call is not None
    datas_list = analysis_call.kwargs.get("datas", [])
    binaries_list = analysis_call.kwargs.get("binaries", [])

    for src, dest in datas_list:
        assert "\\" not in dest, (
            f"Found backslash in destination path for data asset: {dest}"
        )
    for src, dest in binaries_list:
        assert "\\" not in dest, (
            f"Found backslash in destination path for binary asset: {dest}"
        )


def test_spec_file_recursive_metadata_collection_and_excludes(tmp_path, monkeypatch):
    """Verify smart-autosorter.spec collects recursive runtime metadata, skips excluded packages, and fails closed on missing required metadata."""
    spec_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "smart-autosorter.spec"
    )
    with open(spec_path, encoding="utf-8") as f:
        spec_content = f.read()

    monkeypatch.chdir(tmp_path)

    def _run_spec(lite_flag, copy_metadata_side_effect, extra_env=None):
        mock_globals = {
            "Analysis": MagicMock(),
            "PYZ": MagicMock(),
            "EXE": MagicMock(),
            "COLLECT": MagicMock(),
            "SPEC": os.path.join(str(tmp_path), "smart-autosorter.spec"),
            "__file__": spec_path,
        }
        mock_hooks = MagicMock()
        mock_hooks.collect_all.return_value = ([], [], [])
        mock_hooks.collect_data_files.return_value = []
        mock_hooks.copy_metadata.side_effect = copy_metadata_side_effect

        env = {"LITE_BUILD": lite_flag, "CPU_BUILD": "0"}
        if extra_env:
            env.update(extra_env)

        with (
            patch.dict("os.environ", env),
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
        return mock_globals, mock_hooks

    # 1. Full build (LITE_BUILD=0): queries smart-autosorter + ML packages recursively
    # and skips base excludes (e.g. httpx).
    def full_copy_metadata(pkg, recursive=False):
        if pkg == "smart-autosorter":
            return [
                (
                    "/sp/smart_autosorter-0.1.0.dist-info",
                    "smart_autosorter-0.1.0.dist-info",
                ),
                ("/sp/scikit_learn-1.9.1.dist-info", "scikit_learn-1.9.1.dist-info"),
                ("/sp/httpx-0.28.1.dist-info", "httpx-0.28.1.dist-info"),
            ]
        return [
            (
                f"/sp/{pkg.replace('-', '_')}-1.0.0.dist-info",
                f"{pkg.replace('-', '_')}-1.0.0.dist-info",
            )
        ]

    full_globals, full_hooks = _run_spec("0", full_copy_metadata)
    called_recursive = [
        call.args[0]
        for call in full_hooks.copy_metadata.call_args_list
        if call.kwargs.get("recursive") is True
    ]
    assert set(called_recursive) == {
        "smart-autosorter",
        "easyocr",
        "transformers",
        "onnxruntime",
        "llama-cpp-python",
        "torch",
    }
    full_dests = {
        dest for _, dest in full_globals["Analysis"].call_args.kwargs["datas"]
    }
    assert "smart_autosorter-0.1.0.dist-info" in full_dests
    assert "scikit_learn-1.9.1.dist-info" in full_dests
    assert "llama_cpp_python-1.0.0.dist-info" in full_dests
    assert "httpx-0.28.1.dist-info" not in full_dests

    # 2. Lite build (LITE_BUILD=1): skips ML packages and filters out lite-excluded packages
    # from smart-autosorter's recursive metadata.
    def lite_copy_metadata(pkg, recursive=False):
        if pkg == "smart-autosorter":
            return [
                (
                    "/sp/smart_autosorter-0.1.0.dist-info",
                    "smart_autosorter-0.1.0.dist-info",
                ),
                ("/sp/textual-8.2.8.dist-info", "textual-8.2.8.dist-info"),
                (
                    "/sp/sqlcipher3_wheels-0.5.7.dist-info",
                    "sqlcipher3_wheels-0.5.7.dist-info",
                ),
                ("/sp/scipy-1.18.1.dist-info", "scipy-1.18.1.dist-info"),
                ("/sp/scikit_learn-1.9.1.dist-info", "scikit_learn-1.9.1.dist-info"),
                ("/sp/pandas-3.1.1.dist-info", "pandas-3.1.1.dist-info"),
                ("/sp/numpy-2.5.5.dist-info", "numpy-2.5.5.dist-info"),
                ("/sp/lxml-6.1.3.dist-info", "lxml-6.1.3.dist-info"),
            ]
        raise AssertionError(f"Unexpected metadata lookup in lite mode: {pkg}")

    lite_globals, lite_hooks = _run_spec("1", lite_copy_metadata)
    lite_called = [call.args[0] for call in lite_hooks.copy_metadata.call_args_list]
    assert lite_called == ["smart-autosorter"]
    lite_datas = lite_globals["Analysis"].call_args.kwargs["datas"]
    lite_dests = {dest for _, dest in lite_datas}
    staged_marker = tmp_path / "build" / "LITE_BUILD"
    assert staged_marker.is_file()
    assert not (tmp_path / "LITE_BUILD").exists()
    assert (str(staged_marker), ".") in lite_datas
    assert (str(staged_marker), "_internal") in lite_datas
    assert "smart_autosorter-0.1.0.dist-info" in lite_dests
    assert "textual-8.2.8.dist-info" in lite_dests
    assert "sqlcipher3_wheels-0.5.7.dist-info" in lite_dests
    for excluded_dist in (
        "scipy-1.18.1.dist-info",
        "scikit_learn-1.9.1.dist-info",
        "pandas-3.1.1.dist-info",
        "numpy-2.5.5.dist-info",
        "lxml-6.1.3.dist-info",
    ):
        assert excluded_dist not in lite_dests

    # 3. CPU build (LITE_BUILD=0, CPU_BUILD=1): stages CPU_BUILD marker alongside ML packages.
    cpu_globals, _ = _run_spec("0", full_copy_metadata, extra_env={"CPU_BUILD": "1"})
    cpu_datas = cpu_globals["Analysis"].call_args.kwargs["datas"]
    staged_cpu_marker = tmp_path / "build" / "CPU_BUILD"
    assert staged_cpu_marker.is_file()
    assert (str(staged_cpu_marker), ".") in cpu_datas
    assert (str(staged_cpu_marker), "_internal") in cpu_datas


def test_spec_file_fails_closed_on_missing_required_packages_and_sqlcipher(
    tmp_path, monkeypatch
):
    """Verify smart-autosorter.spec raises RuntimeError when collect_all, copy_metadata, required collect_data_files, or sqlcipher3 fail."""
    import importlib.metadata
    import importlib.util

    spec_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "smart-autosorter.spec"
    )
    with open(spec_path, encoding="utf-8") as f:
        spec_content = f.read()

    monkeypatch.chdir(tmp_path)

    def _exec_spec(
        *,
        collect_all_side_effect=None,
        copy_metadata_side_effect=None,
        collect_data_files_side_effect=None,
        find_spec_side_effect=None,
    ):
        mock_globals = {
            "Analysis": MagicMock(),
            "PYZ": MagicMock(),
            "EXE": MagicMock(),
            "COLLECT": MagicMock(),
            "SPEC": os.path.join(str(tmp_path), "smart-autosorter.spec"),
            "__file__": spec_path,
        }
        mock_hooks = MagicMock()
        mock_hooks.collect_all.return_value = ([], [], [])
        if collect_all_side_effect is not None:
            mock_hooks.collect_all.side_effect = collect_all_side_effect
        mock_hooks.copy_metadata.return_value = []
        if copy_metadata_side_effect is not None:
            mock_hooks.copy_metadata.side_effect = copy_metadata_side_effect
        mock_hooks.collect_data_files.return_value = []
        if collect_data_files_side_effect is not None:
            mock_hooks.collect_data_files.side_effect = collect_data_files_side_effect

        patches = [
            patch.dict("os.environ", {"LITE_BUILD": "0", "CPU_BUILD": "0"}),
            patch.dict(
                sys.modules,
                {
                    "PyInstaller": MagicMock(),
                    "PyInstaller.utils": MagicMock(),
                    "PyInstaller.utils.hooks": mock_hooks,
                },
            ),
        ]
        if find_spec_side_effect is not None:
            patches.append(
                patch("importlib.util.find_spec", side_effect=find_spec_side_effect)
            )

        with patches[0], patches[1]:
            if len(patches) == 3:
                with patches[2]:
                    exec(spec_content, mock_globals)
            else:
                exec(spec_content, mock_globals)

    # 1. Missing ML package in collect_all fails closed
    def fail_torch_collect(pkg):
        if pkg == "torch":
            raise ModuleNotFoundError("No module named 'torch'")
        return ([], [], [])

    with pytest.raises(
        RuntimeError, match="Could not collect required package 'torch'"
    ):
        _exec_spec(collect_all_side_effect=fail_torch_collect)

    # 2. Missing ML package metadata in copy_metadata fails closed
    def fail_easyocr_metadata(pkg, recursive=False):
        if pkg == "easyocr":
            raise importlib.metadata.PackageNotFoundError("easyocr")
        return []

    with pytest.raises(
        RuntimeError, match="Could not collect metadata for required package 'easyocr'"
    ):
        _exec_spec(copy_metadata_side_effect=fail_easyocr_metadata)

    # 3. Missing required schema package in collect_data_files fails closed
    def fail_jsonschema_data(pkg):
        if pkg == "jsonschema":
            raise FileNotFoundError("jsonschema data missing")
        return []

    with pytest.raises(
        RuntimeError,
        match="Could not collect data files for required schema package 'jsonschema'",
    ):
        _exec_spec(collect_data_files_side_effect=fail_jsonschema_data)

    # 4. Missing sqlcipher3 fails closed
    real_find_spec = importlib.util.find_spec

    def hide_sqlcipher(name, *args, **kwargs):
        if name == "sqlcipher3":
            return None
        return real_find_spec(name, *args, **kwargs)

    with pytest.raises(
        RuntimeError, match="sqlcipher3 not found in active environment"
    ):
        _exec_spec(find_spec_side_effect=hide_sqlcipher)

    # 5. Absent optional legacy rfc3987 aliases do NOT fail the build
    def hide_optional_aliases(name, *args, **kwargs):
        if name in ("rfc3987_syntax", "rfc3987"):
            return None
        return real_find_spec(name, *args, **kwargs)

    _exec_spec(find_spec_side_effect=hide_optional_aliases)


def test_spec_collects_textual_widget_submodules(tmp_path, monkeypatch):
    """Verify smart-autosorter.spec bundles lazily-imported textual.widgets submodules."""
    spec_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "smart-autosorter.spec"
    )
    with open(spec_path, encoding="utf-8") as f:
        spec_content = f.read()

    monkeypatch.chdir(tmp_path)
    mock_analysis = MagicMock()
    mock_globals = {
        "Analysis": mock_analysis,
        "PYZ": MagicMock(),
        "EXE": MagicMock(),
        "COLLECT": MagicMock(),
        "SPEC": os.path.join(str(tmp_path), "smart-autosorter.spec"),
        "__file__": spec_path,
    }
    mock_hooks = MagicMock()
    mock_hooks.collect_all.return_value = ([], [], [])
    mock_hooks.copy_metadata.return_value = []
    mock_hooks.collect_data_files.return_value = []
    mock_hooks.collect_submodules.return_value = [
        "textual.widgets._tab_pane",
        "textual.widgets._switch",
    ]

    with (
        patch.dict("os.environ", {"LITE_BUILD": "1", "CPU_BUILD": "0"}),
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

    mock_hooks.collect_submodules.assert_called_once_with("textual.widgets")
    hiddenimports = mock_analysis.call_args.kwargs["hiddenimports"]
    assert "textual.widgets._tab_pane" in hiddenimports
    assert "textual.widgets._switch" in hiddenimports


def test_spec_collects_torchvision_and_wires_sqlite3_runtime_hook(
    tmp_path, monkeypatch
):
    """Verify full/CPU builds collect torchvision and register the sqlite3 runtime hook."""
    spec_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "smart-autosorter.spec"
    )
    with open(spec_path, encoding="utf-8") as f:
        spec_content = f.read()

    monkeypatch.chdir(tmp_path)
    mock_analysis = MagicMock()
    mock_globals = {
        "Analysis": mock_analysis,
        "PYZ": MagicMock(),
        "EXE": MagicMock(),
        "COLLECT": MagicMock(),
        "SPEC": os.path.join(str(tmp_path), "smart-autosorter.spec"),
        "__file__": spec_path,
    }
    mock_hooks = MagicMock()
    mock_hooks.collect_all.return_value = ([], [], [])
    mock_hooks.copy_metadata.return_value = []
    mock_hooks.collect_data_files.return_value = []
    mock_hooks.collect_submodules.return_value = []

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

    collected_pkgs = [call.args[0] for call in mock_hooks.collect_all.call_args_list]
    assert "torchvision" in collected_pkgs
    assert mock_analysis.call_args.kwargs["runtime_hooks"] == [
        "scripts/pyinstaller_rthook_sqlite3.py"
    ]
    spec_excludes = mock_analysis.call_args.kwargs["excludes"]
    assert "numba" in spec_excludes
    assert "llvmlite" in spec_excludes
    is_excluded_metadata = mock_globals["is_excluded_metadata"]
    assert callable(is_excluded_metadata)
    assert (
        is_excluded_metadata(
            "/venv/lib/site-packages/numba-0.68.1.dist-info/METADATA",
            "numba-0.68.1.dist-info",
            spec_excludes,
        )
        is True
    )
    assert (
        is_excluded_metadata(
            "/venv/lib/site-packages/llvmlite-0.46.0.dist-info/METADATA",
            "llvmlite-0.46.0.dist-info",
            spec_excludes,
        )
        is True
    )
    is_web_asset = mock_globals["is_web_asset"]
    assert callable(is_web_asset)
    assert is_web_asset("sklearn/utils/_repr_html/estimator.css") is False
    assert is_web_asset("sklearn\\utils\\_repr_html\\params.css") is False
    assert is_web_asset("nicegui/static/style.css") is True
    assert is_web_asset("other/app.css") is True


def test_pyinstaller_rthook_sqlite3_aliases_when_stdlib_sqlite3_missing():
    """Verify the sqlite3 runtime hook aliases sqlcipher3.dbapi2 only when sqlite3 is absent."""
    from scripts import pyinstaller_rthook_sqlite3

    fake_dbapi2 = MagicMock(name="sqlcipher3.dbapi2")
    fake_sqlcipher3 = MagicMock(dbapi2=fake_dbapi2)

    # When sqlite3 is absent from sys.modules and find_spec returns None, alias is installed.
    with (
        patch.dict(sys.modules, {"sqlcipher3": fake_sqlcipher3}, clear=False),
        patch("importlib.util.find_spec", return_value=None),
    ):
        sys.modules.pop("sqlite3", None)
        assert pyinstaller_rthook_sqlite3.install_sqlite3_alias() is True
        assert sys.modules["sqlite3"] is fake_dbapi2

        # Calling again is a no-op because sqlite3 is already registered.
        assert pyinstaller_rthook_sqlite3.install_sqlite3_alias() is False

    # When stdlib sqlite3 is discoverable, the hook does not override it.
    with patch("importlib.util.find_spec", return_value=MagicMock()):
        sys.modules.pop("sqlite3", None)
        assert pyinstaller_rthook_sqlite3.install_sqlite3_alias() is False
        assert "sqlite3" not in sys.modules
