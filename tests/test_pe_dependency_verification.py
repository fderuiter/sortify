"""Unit tests for PE binary dependency verification and dynamic CRT library discovery."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scripts.verify_pe_dependencies import (
    is_system_dll,
    verify_pe_dependencies,
)

pytestmark = pytest.mark.cross_platform


def test_is_system_dll_whitelist():
    """Verify system DLL whitelist matching logic."""
    assert is_system_dll("kernel32.dll") is True
    assert is_system_dll("KERNEL32.DLL") is True
    assert is_system_dll("user32.dll") is True
    # psutil and hf_xet link the Performance Data Helper, which ships with Windows
    assert is_system_dll("pdh.dll") is True
    assert is_system_dll("advapi32.dll") is True
    assert is_system_dll("api-ms-win-core-synch-l1-1-0.dll") is True
    assert is_system_dll("ext-ms-win-gdi-desktop-l1-1-0.dll") is True

    # MSVC and UCRT libraries must NOT be whitelisted as system DLLs
    assert is_system_dll("msvcp140.dll") is False
    assert is_system_dll("vcruntime140.dll") is False
    assert is_system_dll("vcruntime140_1.dll") is False
    assert is_system_dll("ucrtbase.dll") is False
    assert is_system_dll("api-ms-win-crt-runtime-l1-1-0.dll") is False
    assert is_system_dll("sqlite3.dll") is False


def test_verify_pe_dependencies_missing_dir(tmp_path: Path):
    """Verify behavior when bundle directory does not exist."""
    non_existent = tmp_path / "does_not_exist"
    success, missing = verify_pe_dependencies(non_existent, allow_empty=True)
    assert success is True
    assert missing == []

    success, missing = verify_pe_dependencies(non_existent, allow_empty=False)
    assert success is False
    assert len(missing) == 1
    assert missing[0][0] == "BUNDLE_DIR"


def test_verify_pe_dependencies_empty_dir(tmp_path: Path):
    """Verify behavior when bundle directory contains no PE files."""
    empty_bundle = tmp_path / "bundle"
    empty_bundle.mkdir()

    success, missing = verify_pe_dependencies(empty_bundle, allow_empty=True)
    assert success is True
    assert missing == []

    success, missing = verify_pe_dependencies(empty_bundle, allow_empty=False)
    assert success is False
    assert len(missing) == 1


def _make_mock_pe(
    machine: int = 0x8664, imports: list[bytes] | None = None
) -> MagicMock:
    """Create a pefile.PE mock with FILE_HEADER.Machine and optional import entries."""
    mock_pe = MagicMock()
    mock_pe.FILE_HEADER.Machine = machine
    entries = []
    for dll in imports or []:
        entry = MagicMock()
        entry.dll = dll
        entries.append(entry)
    mock_pe.DIRECTORY_ENTRY_IMPORT = entries
    return mock_pe


def test_verify_pe_dependencies_satisfied(tmp_path: Path):
    """Verify PE dependency check when all dependencies are satisfied."""
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()

    # Create dummy exe and bundled DLL
    exe_file = bundle_dir / "app.exe"
    exe_file.write_bytes(b"MZ_dummy")
    bundled_dll = bundle_dir / "custom_runtime.dll"
    bundled_dll.write_bytes(b"MZ_dummy")

    mock_pe = _make_mock_pe(
        machine=0x8664, imports=[b"kernel32.dll", b"custom_runtime.dll"]
    )

    with patch("pefile.PE", return_value=mock_pe):
        success, missing = verify_pe_dependencies(bundle_dir)
        assert success is True
        assert missing == []


def test_verify_pe_dependencies_flag_missing_crt(tmp_path: Path):
    """Verify PE dependency check flags missing MSVC/UCRT dynamic dependencies."""
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()

    exe_file = bundle_dir / "app.exe"
    exe_file.write_bytes(b"MZ_dummy")

    mock_pe = _make_mock_pe(
        machine=0x8664,
        imports=[b"kernel32.dll", b"vcruntime140.dll", b"msvcp140.dll"],
    )

    with patch("pefile.PE", return_value=mock_pe):
        success, missing = verify_pe_dependencies(bundle_dir)
        assert success is False
        assert len(missing) == 2
        missing_dlls = {m[1] for m in missing}
        assert "vcruntime140.dll" in missing_dlls
        assert "msvcp140.dll" in missing_dlls


def test_build_script_runs_pe_verification_only_on_windows_strict(
    tmp_path: Path, monkeypatch
):
    """Verify scripts/build.py skips PE checks on non-Windows and calls verify_pe_dependencies(allow_empty=False, expected_arch='x64') on Windows."""
    import sys

    from scripts.build import main as build_main

    dist_dir = tmp_path / "dist" / "smart-autosorter"
    dist_dir.mkdir(parents=True)
    (tmp_path / "LICENSE").write_text("GPL\n", encoding="utf-8")
    docs_dist = dist_dir / "docs"
    docs_dist.mkdir()
    for doc in (
        "user_guide.md",
        "admin_guide.md",
        "architecture.md",
        "troubleshooting.md",
        "keyboard_shortcuts.md",
    ):
        (docs_dist / doc).write_text(f"# {doc}\n", encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    mock_pyi = MagicMock()
    mock_pyi_main = MagicMock()
    mock_pyi.__main__ = mock_pyi_main
    monkeypatch.setitem(sys.modules, "PyInstaller", mock_pyi)
    monkeypatch.setitem(sys.modules, "PyInstaller.__main__", mock_pyi_main)

    mock_spec = MagicMock()
    mock_spec.submodule_search_locations = ["/mock/sqlcipher3"]

    # 1. Linux/macOS: verify_pe_dependencies is never invoked
    (dist_dir / "smart-autosorter").write_text("elf", encoding="utf-8")
    with (
        patch("sys.platform", "linux"),
        patch("importlib.util.find_spec", return_value=mock_spec),
        patch("scripts.verify_pe_dependencies.verify_pe_dependencies") as mock_pe_check,
    ):
        build_main(["--lite"])
        mock_pe_check.assert_not_called()

    # 2. Windows: verify_pe_dependencies is invoked once with allow_empty=False and expected_arch="x64"
    (dist_dir / "smart-autosorter.exe").write_bytes(b"MZ_stub")
    with (
        patch("sys.platform", "win32"),
        patch("importlib.util.find_spec", return_value=mock_spec),
        patch(
            "scripts.verify_pe_dependencies.verify_pe_dependencies",
            return_value=(True, []),
        ) as mock_pe_check,
    ):
        build_main(["--lite"])
        mock_pe_check.assert_called_once_with(
            Path("dist") / "smart-autosorter",
            allow_empty=False,
            expected_arch="x64",
        )


def test_verify_pe_dependencies_fails_closed_on_corrupt_or_non_mz_binaries(
    tmp_path: Path, monkeypatch
):
    """Verify truncated, non-MZ, and corrupt .exe, .dll, and .pyd files fail closed with exit code 1."""
    from scripts.verify_pe_dependencies import main as pe_main

    # 1. Non-MZ text stub (.exe), truncated empty file (.dll), and corrupt MZ payload (.pyd)
    bundle_dir = tmp_path / "corrupt_bundle"
    bundle_dir.mkdir()
    (bundle_dir / "bad_header.exe").write_bytes(b"NOT_A_PE_BINARY")
    (bundle_dir / "truncated.dll").write_bytes(b"")
    (bundle_dir / "corrupt_payload.pyd").write_bytes(b"MZ\x00\x00corrupt_pe_body")

    success, failures = verify_pe_dependencies(bundle_dir)
    assert success is False
    failed_files = {rel_path for rel_path, _ in failures}
    assert failed_files == {"bad_header.exe", "truncated.dll", "corrupt_payload.pyd"}
    assert all(reason.startswith("CORRUPT_PE: ") for _, reason in failures)

    # 2. CLI entrypoint exits with code 1 on corrupt bundle
    monkeypatch.setattr(
        "sys.argv",
        ["verify_pe_dependencies.py", "--bundle-dir", str(bundle_dir)],
    )
    assert pe_main() == 1


def test_verify_pe_dependencies_rejects_x86_and_arm64_mismatches(
    tmp_path: Path, monkeypatch, capsys
):
    """Verify x86 (0x014C) and arm64 (0xAA64) PE binaries fail when x64 is expected."""
    from scripts.verify_pe_dependencies import main as pe_main
    from scripts.windows_pe_utils import (
        PE_MACHINE_ARM64,
        PE_MACHINE_X64,
        PE_MACHINE_X86,
    )

    bundle_dir = tmp_path / "mixed_arch_bundle"
    bundle_dir.mkdir()
    exe_path = bundle_dir / "smart-autosorter.exe"
    x86_dll = bundle_dir / "wrong_x86.dll"
    arm64_pyd = bundle_dir / "wrong_arm64.pyd"
    exe_path.write_bytes(b"MZ_exe")
    x86_dll.write_bytes(b"MZ_x86")
    arm64_pyd.write_bytes(b"MZ_arm64")

    pe_by_name = {
        "smart-autosorter.exe": _make_mock_pe(PE_MACHINE_X64, [b"kernel32.dll"]),
        "wrong_x86.dll": _make_mock_pe(PE_MACHINE_X86, [b"kernel32.dll"]),
        "wrong_arm64.pyd": _make_mock_pe(PE_MACHINE_ARM64, [b"kernel32.dll"]),
    }

    def _pe_factory(path_str: str, fast_load: bool = True) -> MagicMock:
        return pe_by_name[Path(path_str).name]

    with patch("pefile.PE", side_effect=_pe_factory):
        success, failures = verify_pe_dependencies(bundle_dir, expected_arch="x64")
        assert success is False
        by_file = dict(failures)
        assert set(by_file) == {"wrong_x86.dll", "wrong_arm64.pyd"}
        assert "ARCH_MISMATCH:" in by_file["wrong_x86.dll"]
        assert "0x014C" in by_file["wrong_x86.dll"]
        assert "ARCH_MISMATCH:" in by_file["wrong_arm64.pyd"]
        assert "0xAA64" in by_file["wrong_arm64.pyd"]

        monkeypatch.setattr(
            "sys.argv",
            [
                "verify_pe_dependencies.py",
                "--bundle-dir",
                str(bundle_dir),
                "--expected-arch",
                "x64",
            ],
        )
        assert pe_main() == 1
        stderr = capsys.readouterr().err
        assert "wrong_x86.dll" in stderr
        assert "wrong_arm64.pyd" in stderr

    # Verify --expected-arch arm64 passes when all binaries are arm64
    arm64_bundle = tmp_path / "arm64_bundle"
    arm64_bundle.mkdir()
    (arm64_bundle / "app.exe").write_bytes(b"MZ_arm64")
    with patch(
        "pefile.PE", return_value=_make_mock_pe(PE_MACHINE_ARM64, [b"kernel32.dll"])
    ):
        success, failures = verify_pe_dependencies(arm64_bundle, expected_arch="arm64")
        assert success is True
        assert failures == []


def test_verify_pe_dependencies_rejects_debug_crt_bundled_and_imported(
    tmp_path: Path, monkeypatch
):
    """Verify bundled or imported debug CRT DLLs are rejected."""
    from scripts.verify_pe_dependencies import main as pe_main
    from scripts.windows_pe_utils import PE_MACHINE_X64

    bundle_dir = tmp_path / "debug_crt_bundle"
    bundle_dir.mkdir()
    (bundle_dir / "app.exe").write_bytes(b"MZ_exe")
    (bundle_dir / "vcruntime140d.dll").write_bytes(b"MZ_debug_dll")
    (bundle_dir / "ucrtbased.dll").write_bytes(b"MZ_debug_ucrt")

    pe_by_name = {
        "app.exe": _make_mock_pe(
            PE_MACHINE_X64,
            [b"kernel32.dll", b"msvcp140d.dll", b"concrt140d.dll", b"vcomp140d.dll"],
        ),
        "vcruntime140d.dll": _make_mock_pe(PE_MACHINE_X64, [b"kernel32.dll"]),
        "ucrtbased.dll": _make_mock_pe(PE_MACHINE_X64, [b"kernel32.dll"]),
    }

    with patch(
        "pefile.PE", side_effect=lambda p, fast_load=True: pe_by_name[Path(p).name]
    ):
        success, failures = verify_pe_dependencies(bundle_dir, expected_arch="x64")
        assert success is False
        assert ("vcruntime140d.dll", "DEBUG_CRT: vcruntime140d.dll") in failures
        assert ("ucrtbased.dll", "DEBUG_CRT: ucrtbased.dll") in failures
        assert ("app.exe", "DEBUG_CRT_IMPORT: msvcp140d.dll") in failures
        assert ("app.exe", "DEBUG_CRT_IMPORT: concrt140d.dll") in failures
        assert ("app.exe", "DEBUG_CRT_IMPORT: vcomp140d.dll") in failures

        monkeypatch.setattr(
            "sys.argv",
            [
                "verify_pe_dependencies.py",
                "--bundle-dir",
                str(bundle_dir),
                "--expected-arch",
                "x64",
            ],
        )
        assert pe_main() == 1


def test_verify_pe_dependencies_enforces_loader_search_paths(tmp_path: Path):
    """Verify non-system imports resolve only from binary dir, bundle root, _internal, or sqlcipher3."""
    from scripts.windows_pe_utils import PE_MACHINE_X64

    # 1. DLLs in valid loader search paths pass
    valid_bundle = tmp_path / "valid_paths"
    (valid_bundle / "_internal").mkdir(parents=True)
    (valid_bundle / "sqlcipher3").mkdir(parents=True)
    (valid_bundle / "plugins").mkdir(parents=True)

    (valid_bundle / "app.exe").write_bytes(b"MZ_exe")
    (valid_bundle / "root_dep.dll").write_bytes(b"MZ_root")
    (valid_bundle / "_internal" / "internal_dep.dll").write_bytes(b"MZ_int")
    (valid_bundle / "sqlcipher3" / "sqlcipher_dep.dll").write_bytes(b"MZ_sql")
    (valid_bundle / "plugins" / "ext.pyd").write_bytes(b"MZ_pyd")
    (valid_bundle / "plugins" / "sibling_dep.dll").write_bytes(b"MZ_sib")

    valid_pe_map = {
        "app.exe": _make_mock_pe(
            PE_MACHINE_X64,
            [b"root_dep.dll", b"internal_dep.dll", b"sqlcipher_dep.dll"],
        ),
        "ext.pyd": _make_mock_pe(
            PE_MACHINE_X64, [b"sibling_dep.dll", b"internal_dep.dll"]
        ),
    }
    default_pe = _make_mock_pe(PE_MACHINE_X64, [b"kernel32.dll"])

    with patch(
        "pefile.PE",
        side_effect=lambda p, fast_load=True: valid_pe_map.get(
            Path(p).name, default_pe
        ),
    ):
        success, failures = verify_pe_dependencies(valid_bundle, expected_arch="x64")
        assert success is True
        assert failures == []

    # 2. DLL placed only in an unreachable subdirectory fails
    unreachable_bundle = tmp_path / "unreachable_paths"
    (unreachable_bundle / "nested" / "hidden").mkdir(parents=True)
    (unreachable_bundle / "app.exe").write_bytes(b"MZ_exe")
    (unreachable_bundle / "nested" / "hidden" / "hidden_dep.dll").write_bytes(b"MZ_hid")

    unreachable_pe_map = {
        "app.exe": _make_mock_pe(PE_MACHINE_X64, [b"hidden_dep.dll"]),
        "hidden_dep.dll": default_pe,
    }

    with patch(
        "pefile.PE",
        side_effect=lambda p, fast_load=True: unreachable_pe_map[Path(p).name],
    ):
        success, failures = verify_pe_dependencies(
            unreachable_bundle, expected_arch="x64"
        )
        assert success is False
        assert failures == [("app.exe", "hidden_dep.dll")]


def test_verify_pe_dependencies_allows_internal_package_dll_dirs_and_blocks_arbitrary(
    tmp_path: Path,
):
    """Verify _internal package DLL dirs (torch/lib, *.libs, sqlcipher3) resolve for _internal binaries while arbitrary nested dirs still fail."""
    from scripts.windows_pe_utils import PE_MACHINE_X64

    bundle = tmp_path / "pyinstaller6_bundle"
    (bundle / "_internal" / "torch" / "lib").mkdir(parents=True)
    (bundle / "_internal" / "torchvision").mkdir(parents=True)
    (bundle / "_internal" / "numpy" / "_core").mkdir(parents=True)
    (bundle / "_internal" / "numpy.libs").mkdir(parents=True)
    (bundle / "_internal" / "sqlcipher3").mkdir(parents=True)
    (bundle / "_internal" / "random" / "hidden").mkdir(parents=True)

    (bundle / "smart-autosorter.exe").write_bytes(b"MZ_exe")
    (bundle / "_internal" / "torch" / "_C.pyd").write_bytes(b"MZ_torch_c")
    (bundle / "_internal" / "torch" / "lib" / "torch_cpu.dll").write_bytes(b"MZ_tcpu")
    (bundle / "_internal" / "torchvision" / "_C.pyd").write_bytes(b"MZ_tv_c")
    (bundle / "_internal" / "numpy" / "_core" / "_multiarray_umath.pyd").write_bytes(
        b"MZ_np"
    )
    (bundle / "_internal" / "numpy.libs" / "libscipy_openblas64.dll").write_bytes(
        b"MZ_blas"
    )
    (bundle / "_internal" / "sqlcipher3" / "sqlite3.dll").write_bytes(b"MZ_sql")
    (bundle / "_internal" / "random" / "hidden" / "unregistered.dll").write_bytes(
        b"MZ_hidden"
    )

    default_pe = _make_mock_pe(PE_MACHINE_X64, [b"kernel32.dll"])
    valid_pe_map = {
        "smart-autosorter.exe": _make_mock_pe(
            PE_MACHINE_X64, [b"kernel32.dll", b"sqlite3.dll"]
        ),
        "_C.pyd": _make_mock_pe(PE_MACHINE_X64, [b"kernel32.dll", b"torch_cpu.dll"]),
        "_multiarray_umath.pyd": _make_mock_pe(
            PE_MACHINE_X64, [b"kernel32.dll", b"libscipy_openblas64.dll"]
        ),
    }

    with patch(
        "pefile.PE",
        side_effect=lambda p, fast_load=True: valid_pe_map.get(
            Path(p).name, default_pe
        ),
    ):
        success, failures = verify_pe_dependencies(bundle, expected_arch="x64")
        assert success is True
        assert failures == []

    # Arbitrary nested directory inside _internal must still fail
    bad_pe_map = dict(valid_pe_map)
    bad_pe_map["_multiarray_umath.pyd"] = _make_mock_pe(
        PE_MACHINE_X64, [b"unregistered.dll"]
    )
    with patch(
        "pefile.PE",
        side_effect=lambda p, fast_load=True: bad_pe_map.get(Path(p).name, default_pe),
    ):
        success, failures = verify_pe_dependencies(bundle, expected_arch="x64")
        assert success is False
        assert failures == [
            ("_internal/numpy/_core/_multiarray_umath.pyd", "unregistered.dll")
        ]


def test_windows_pe_utils_harvester_filters_arch_debug_and_pruned_dirs(tmp_path: Path):
    """Verify DLL harvester prunes disallowed redist dirs, rejects debug CRTs, and filters PE machine types before deduplicating."""
    from scripts.windows_pe_utils import (
        COMMON_REDIST_DIRS,
        PE_MACHINE_ARM64,
        PE_MACHINE_X64,
        PE_MACHINE_X86,
        collect_redist_search_dirs,
        harvest_windows_dlls,
    )

    # 1. SysWOW64 must never appear in COMMON_REDIST_DIRS
    assert all("syswow64" not in d.lower() for d in COMMON_REDIST_DIRS)

    # 2. Redist walker prunes arm64, x86, onecore, debug_nonredist, and spectre
    redist_root = tmp_path / "MSVC_Redist"
    for bad_subdir in ("arm64", "x86", "onecore", "debug_nonredist", "spectre"):
        bad_dir = redist_root / bad_subdir
        bad_dir.mkdir(parents=True)
        (bad_dir / "vcruntime140.dll").write_bytes(b"MZ_bad")

    x64_dir = redist_root / "x64" / "Microsoft.VC143.CRT"
    x64_dir.mkdir(parents=True)
    good_vc = x64_dir / "vcruntime140.dll"
    good_vc.write_bytes(b"MZ_x64")
    debug_vc = x64_dir / "vcruntime140d.dll"
    debug_vc.write_bytes(b"MZ_x64_debug")

    discovered_dirs = collect_redist_search_dirs([redist_root])
    discovered_resolved = {Path(d).resolve() for d in discovered_dirs}
    assert x64_dir.resolve() in discovered_resolved
    for bad_subdir in ("arm64", "x86", "onecore", "debug_nonredist", "spectre"):
        assert (redist_root / bad_subdir).resolve() not in discovered_resolved

    # 3. Wrong-arch DLL encountered first must NOT block a subsequent valid x64 DLL with the same filename
    dir_wrong_first = tmp_path / "dir_a_wrong"
    dir_wrong_first.mkdir()
    wrong_x86_msvcp = dir_wrong_first / "msvcp140.dll"
    wrong_x86_msvcp.write_bytes(b"MZ_x86")
    wrong_arm64_ucrt = dir_wrong_first / "ucrtbase.dll"
    wrong_arm64_ucrt.write_bytes(b"MZ_arm64")
    debug_msvcp = dir_wrong_first / "msvcp140d.dll"
    debug_msvcp.write_bytes(b"MZ_debug")

    dir_x64_second = tmp_path / "dir_b_x64"
    dir_x64_second.mkdir()
    good_msvcp = dir_x64_second / "msvcp140.dll"
    good_msvcp.write_bytes(b"MZ_x64")
    good_ucrt = dir_x64_second / "ucrtbase.dll"
    good_ucrt.write_bytes(b"MZ_x64")

    machine_by_path = {
        str(wrong_x86_msvcp.resolve()): PE_MACHINE_X86,
        str(wrong_arm64_ucrt.resolve()): PE_MACHINE_ARM64,
        str(debug_msvcp.resolve()): PE_MACHINE_X64,
        str(debug_vc.resolve()): PE_MACHINE_X64,
        str(good_vc.resolve()): PE_MACHINE_X64,
        str(good_msvcp.resolve()): PE_MACHINE_X64,
        str(good_ucrt.resolve()): PE_MACHINE_X64,
    }

    def _pe_factory(path_str: str, fast_load: bool = True) -> MagicMock:
        return _make_mock_pe(machine_by_path[str(Path(path_str).resolve())])

    with patch("pefile.PE", side_effect=_pe_factory):
        harvested = harvest_windows_dlls(
            [dir_wrong_first, dir_x64_second, x64_dir],
            expected_arch="x64",
        )

    harvested_sources = {Path(src).resolve() for src, _ in harvested}
    assert harvested_sources == {
        good_msvcp.resolve(),
        good_ucrt.resolve(),
        good_vc.resolve(),
    }
    # Each harvested DLL is placed in both '.' and 'sqlcipher3'
    for src in harvested_sources:
        dests = {dest for s, dest in harvested if Path(s).resolve() == src}
        assert dests == {".", "sqlcipher3"}


def test_windows_pe_utils_harvester_rejects_debug_crt_companions_and_debug_imports(
    tmp_path: Path,
):
    """Verify companion MSVC debug CRT DLLs and any DLL importing a debug CRT are never harvested."""
    from scripts.windows_pe_utils import (
        PE_MACHINE_X64,
        harvest_windows_dlls,
        is_debug_crt_dll,
        is_intended_windows_runtime_dll,
    )

    # Companion MSVC debug CRT DLLs (installed into System32 by VS 2022) must be rejected
    for debug_name in (
        "vcruntime140d.dll",
        "vcruntime140_1d.dll",
        "vcruntime140d_1.dll",
        "vcruntime140d_threads.dll",
        "msvcp140d.dll",
        "msvcp140_1d.dll",
        "msvcp140_2d.dll",
        "msvcp140d_atomic_wait.dll",
        "msvcp140d_codecvt_ids.dll",
        "ucrtbased.dll",
        "concrt140d.dll",
        "vcomp140d.dll",
        "mfc140ud.dll",
    ):
        assert is_debug_crt_dll(debug_name) is True, debug_name
        assert is_intended_windows_runtime_dll(debug_name) is False, debug_name

    # Intended release runtime DLLs must be accepted
    for release_name in (
        "msvcp140.dll",
        "msvcp140_1.dll",
        "msvcp140_2.dll",
        "msvcp140_atomic_wait.dll",
        "msvcp140_codecvt_ids.dll",
        "vcruntime140.dll",
        "vcruntime140_1.dll",
        "vcruntime140_threads.dll",
        "concrt140.dll",
        "vcomp140.dll",
        "ucrtbase.dll",
        "api-ms-win-crt-runtime-l1-1-0.dll",
        "libcrypto-3-x64.dll",
        "libssl-3-x64.dll",
        "sqlite3.dll",
    ):
        assert is_debug_crt_dll(release_name) is False, release_name
        assert is_intended_windows_runtime_dll(release_name) is True, release_name

    # Unintended CLR/enclave or random DLLs matching loose substrings must not be selected
    assert is_intended_windows_runtime_dll("ucrtbase_enclave.dll") is False
    assert is_intended_windows_runtime_dll("vcruntime140_clr0400.dll") is False

    # Simulate System32 containing both release and debug companion DLLs, plus a
    # debug-linked libcrypto in an earlier directory and a release libcrypto later.
    dir_debug_first = tmp_path / "dir_debug_first"
    dir_debug_first.mkdir()
    debug_libcrypto = dir_debug_first / "libcrypto-3-x64.dll"
    debug_libcrypto.write_bytes(b"MZ_debug_crypto")
    for companion in (
        "msvcp140_1d.dll",
        "msvcp140_2d.dll",
        "msvcp140d_atomic_wait.dll",
        "msvcp140d_codecvt_ids.dll",
        "vcruntime140d_threads.dll",
        "ucrtbase_enclave.dll",
    ):
        (dir_debug_first / companion).write_bytes(b"MZ_unintended")

    dir_release = tmp_path / "dir_release"
    dir_release.mkdir()
    release_libcrypto = dir_release / "libcrypto-3-x64.dll"
    release_libcrypto.write_bytes(b"MZ_release_crypto")
    release_msvcp = dir_release / "msvcp140_atomic_wait.dll"
    release_msvcp.write_bytes(b"MZ_release_msvcp")

    pe_by_path = {
        str(debug_libcrypto.resolve()): _make_mock_pe(
            PE_MACHINE_X64, [b"kernel32.dll", b"vcruntime140d.dll", b"ucrtbased.dll"]
        ),
        str(release_libcrypto.resolve()): _make_mock_pe(
            PE_MACHINE_X64, [b"kernel32.dll", b"vcruntime140.dll"]
        ),
        str(release_msvcp.resolve()): _make_mock_pe(
            PE_MACHINE_X64, [b"kernel32.dll", b"msvcp140.dll", b"vcruntime140.dll"]
        ),
    }

    def _pe_factory(path_str: str, fast_load: bool = True) -> MagicMock:
        key = str(Path(path_str).resolve())
        if key in pe_by_path:
            return pe_by_path[key]
        return _make_mock_pe(PE_MACHINE_X64, [b"vcruntime140d.dll", b"ucrtbased.dll"])

    with patch("pefile.PE", side_effect=_pe_factory):
        harvested = harvest_windows_dlls(
            [dir_debug_first, dir_release],
            expected_arch="x64",
        )

    harvested_sources = {Path(src).resolve() for src, _ in harvested}
    assert harvested_sources == {
        release_libcrypto.resolve(),
        release_msvcp.resolve(),
    }
