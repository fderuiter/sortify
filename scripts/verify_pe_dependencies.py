#!/usr/bin/env python3
"""Static PE (Portable Executable) Binary Dependency Verification Script.

Inspects compiled Windows binaries (.exe, .dll, .pyd) in the target output bundle
directory to verify that every dynamic library dependency required by the executable
and native components is either a standard Windows system DLL or present in the bundle.
"""

import argparse
import struct
import sys
from pathlib import Path

import pefile

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.windows_pe_utils import (  # noqa: E402
    PE_MACHINE_TYPES,
    format_pe_machine,
    inspect_pe_binary,
    is_debug_crt_dll,
    normalize_arch_name,
    resolve_expected_machine,
)

# Whitelist of standard Windows OS system DLLs present on clean Windows installations
STANDARD_SYSTEM_DLLS: set[str] = {
    "kernel32.dll",
    "kernelbase.dll",
    "user32.dll",
    "gdi32.dll",
    "gdi32full.dll",
    "win32u.dll",
    "advapi32.dll",
    "shell32.dll",
    "shlwapi.dll",
    "ole32.dll",
    "oleaut32.dll",
    "combase.dll",
    "comctl32.dll",
    "ws2_32.dll",
    "rpcrt4.dll",
    "version.dll",
    "ntdll.dll",
    "sechost.dll",
    "msvcrt.dll",
    "bcrypt.dll",
    "crypt32.dll",
    "imm32.dll",
    "setupapi.dll",
    "iphlpapi.dll",
    "userenv.dll",
    "dwmapi.dll",
    "uxtheme.dll",
    "winmm.dll",
    "wsock32.dll",
    "dnsapi.dll",
    "mpr.dll",
    "netapi32.dll",
    "psapi.dll",
    "wintrust.dll",
    "cryptbase.dll",
    "sspicli.dll",
    "profapi.dll",
    "powrprof.dll",
    "cfgmgr32.dll",
    "devobj.dll",
    "wtsapi32.dll",
    "urlmon.dll",
    "wininet.dll",
    "normaliz.dll",
    "msi.dll",
    "bcryptprimitives.dll",
    "ncrypt.dll",
    "d3d11.dll",
    "dxgi.dll",
    "opengl32.dll",
    "apphelp.dll",
    "cryptsp.dll",
    "rsaenh.dll",
    "imagehlp.dll",
    "dbghelp.dll",
    "sfc.dll",
    "sfc_os.dll",
    "propsys.dll",
    "clbcatq.dll",
    "mswsock.dll",
    "dhcpcsvc.dll",
    "secur32.dll",
    "authz.dll",
    "schannel.dll",
    "cryptnet.dll",
    "sensapi.dll",
    "credui.dll",
    "gpapi.dll",
    "cabinet.dll",
    "pdh.dll",  # Performance Data Helper; psutil and hf_xet link it
}


def is_system_dll(dll_name: str) -> bool:
    """Check if a DLL name matches standard Windows system whitelist or OS API sets."""
    name_lower = dll_name.lower()
    if name_lower in STANDARD_SYSTEM_DLLS:
        return True
    if (
        name_lower.startswith(("api-ms-win-", "ext-ms-win-"))
    ) and not name_lower.startswith("api-ms-win-crt-"):
        return True
    return False


def extract_pe_imports(pe_path: Path) -> list[str]:
    """Parse PE header and return list of imported DLL names.

    Raises ValueError if the file lacks the 'MZ' PE magic header, and propagates
    pefile/OSError failures so corrupt binaries fail closed.
    """
    _, imports = inspect_pe_binary(pe_path)
    return imports


_PACKAGE_DLL_SUBDIRS: tuple[str, ...] = ("lib", "libs", ".libs", "capi", "bin")


def _collect_package_dll_dirs(bundle_root: Path) -> tuple[Path, ...]:
    """Discover package-registered DLL directories under ``_internal``.

    Python packages on Windows (``torch``, ``llama_cpp``, ``onnxruntime``, and
    ``delvewheel`` wheels such as ``numpy.libs``, ``scipy.libs``,
    ``scikit_learn.libs``, ``pillow.libs``, ``shapely.libs``) register their
    shared library directories at import time via ``os.add_dll_directory()``.
    """
    internal_dir = bundle_root / "_internal"
    if not internal_dir.is_dir():
        return ()

    discovered: list[Path] = []
    seen: set[Path] = set()

    def _add(candidate: Path) -> None:
        resolved = candidate.resolve()
        if resolved not in seen and resolved.is_dir():
            seen.add(resolved)
            discovered.append(resolved)

    _add(internal_dir / "sqlcipher3")

    try:
        children = sorted(internal_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return tuple(discovered)

    for child in children:
        if not child.is_dir():
            continue
        name_lower = child.name.lower()
        if name_lower.endswith((".libs", "_raw")):
            _add(child)
        for sub in _PACKAGE_DLL_SUBDIRS:
            sub_dir = child / sub
            if sub_dir.is_dir():
                _add(sub_dir)

    return tuple(discovered)


def _resolve_loader_search_dirs(
    pe_file: Path,
    bundle_root: Path,
    *,
    package_dll_dirs: tuple[Path, ...] = (),
) -> tuple[Path, ...]:
    """Return the directories searched by the Windows loader for ``pe_file``."""
    internal_dir = (bundle_root / "_internal").resolve()
    pe_resolved = pe_file.resolve()
    base_dirs: list[Path] = [
        pe_resolved.parent,
        bundle_root,
        internal_dir,
        bundle_root / "sqlcipher3",
        internal_dir / "sqlcipher3",
    ]
    if package_dll_dirs and pe_resolved.is_relative_to(internal_dir):
        base_dirs.extend(package_dll_dirs)
    return tuple(dict.fromkeys(base_dirs))


def verify_pe_dependencies(
    bundle_dir: Path,
    allow_empty: bool = False,
    verbose: bool = False,
    expected_arch: str = "x64",
) -> tuple[bool, list[tuple[str, str]]]:
    """Scan all PE binaries in bundle_dir and verify architecture, debug CRT rules, and loader-reachable dependencies."""
    expected_machine = resolve_expected_machine(expected_arch)
    canonical_arch = normalize_arch_name(expected_arch)

    if not bundle_dir.exists():
        if allow_empty:
            print(f"Bundle directory {bundle_dir} does not exist. Skipping PE check.")
            return True, []
        print(f"Error: Bundle directory not found at {bundle_dir}", file=sys.stderr)
        return False, [("BUNDLE_DIR", f"Directory not found: {bundle_dir}")]

    bundle_root = bundle_dir.resolve()

    # Map each resolved directory inside the bundle to its lowercased filenames
    files_by_dir: dict[Path, set[str]] = {}
    for file_path in bundle_dir.rglob("*"):
        if file_path.is_file():
            files_by_dir.setdefault(file_path.parent.resolve(), set()).add(
                file_path.name.lower()
            )

    # Gather PE binary candidates (.exe, .dll, .pyd)
    pe_candidates = sorted(
        [
            f
            for f in bundle_dir.rglob("*")
            if f.is_file() and f.suffix.lower() in (".exe", ".dll", ".pyd")
        ]
    )

    if not pe_candidates:
        if allow_empty:
            print(f"No PE binaries found in {bundle_dir}. Skipping PE check.")
            return True, []
        print(f"Error: No PE binaries found in {bundle_dir}", file=sys.stderr)
        return False, [("BUNDLE_DIR", f"No PE binaries found in {bundle_dir}")]

    missing_deps: list[tuple[str, str]] = []
    total_checks = 0
    package_dll_dirs = _collect_package_dll_dirs(bundle_root)

    for pe_file in pe_candidates:
        rel_pe_path = pe_file.relative_to(bundle_dir).as_posix()
        if is_debug_crt_dll(pe_file.name):
            missing_deps.append((rel_pe_path, f"DEBUG_CRT: {pe_file.name.lower()}"))

        try:
            machine, imported_dlls = inspect_pe_binary(pe_file)
        except (
            pefile.PEFormatError,
            OSError,
            ValueError,
            TypeError,
            struct.error,
        ) as e:
            print(
                f"Error: Failed to parse PE binary '{rel_pe_path}': {e}",
                file=sys.stderr,
            )
            missing_deps.append((rel_pe_path, f"CORRUPT_PE: {e}"))
            continue

        if machine != expected_machine:
            missing_deps.append(
                (
                    rel_pe_path,
                    f"ARCH_MISMATCH: expected {format_pe_machine(expected_machine)}, found {format_pe_machine(machine)}",
                )
            )

        if verbose:
            print(
                f"Inspecting {rel_pe_path} ({format_pe_machine(machine)}, {len(imported_dlls)} imported DLLs)..."
            )

        loader_search_dirs = _resolve_loader_search_dirs(
            pe_file, bundle_root, package_dll_dirs=package_dll_dirs
        )
        for dll in imported_dlls:
            total_checks += 1
            if is_debug_crt_dll(dll):
                missing_deps.append((rel_pe_path, f"DEBUG_CRT_IMPORT: {dll}"))
                continue
            if is_system_dll(dll):
                continue
            if any(
                dll in files_by_dir.get(search_dir, ())
                for search_dir in loader_search_dirs
            ):
                continue

            missing_deps.append((rel_pe_path, dll))

    success = len(missing_deps) == 0
    if success:
        print(
            f"[PE VERIFICATION PASS] Successfully verified {len(pe_candidates)} {canonical_arch} PE binaries across {total_checks} dynamic imports in {bundle_dir}. Zero missing dynamic dependencies."
        )
    else:
        print(
            f"\n=== PE DEPENDENCY VERIFICATION FAILURE: Missing/unreachable dynamic dependencies, architecture mismatches, debug CRTs, or corrupt binaries in {bundle_dir} ===",
            file=sys.stderr,
        )
        seen = set()
        for rel_path, issue in missing_deps:
            key = (rel_path, issue)
            if key in seen:
                continue
            seen.add(key)
            if issue.startswith("CORRUPT_PE: "):
                print(
                    f"  - Binary '{rel_path}' is corrupt or unparseable ({issue.removeprefix('CORRUPT_PE: ')})",
                    file=sys.stderr,
                )
            elif issue.startswith("ARCH_MISMATCH: "):
                print(
                    f"  - Binary '{rel_path}' has wrong PE architecture ({issue.removeprefix('ARCH_MISMATCH: ')})",
                    file=sys.stderr,
                )
            elif issue.startswith("DEBUG_CRT: "):
                print(
                    f"  - Binary '{rel_path}' is a non-redistributable debug CRT DLL ({issue.removeprefix('DEBUG_CRT: ')})",
                    file=sys.stderr,
                )
            elif issue.startswith("DEBUG_CRT_IMPORT: "):
                print(
                    f"  - Binary '{rel_path}' imports non-redistributable debug CRT DLL '{issue.removeprefix('DEBUG_CRT_IMPORT: ')}'",
                    file=sys.stderr,
                )
            else:
                print(
                    f"  - Binary '{rel_path}' depends on missing or unreachable dynamic library '{issue}'",
                    file=sys.stderr,
                )
        print(
            "\nPlease ensure all Visual C++ and Universal C Runtime libraries are release x64 binaries harvested into valid loader search paths.",
            file=sys.stderr,
            flush=True,
        )

    return success, missing_deps


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify that all PE binary dynamic dependencies exist in valid loader search paths and match the expected PE architecture."
    )
    parser.add_argument(
        "--bundle-dir",
        type=Path,
        default=Path("dist") / "smart-autosorter",
        help="Path to executable bundle output directory",
    )
    parser.add_argument(
        "--allow-empty",
        action="store_true",
        help="Do not fail if bundle directory or PE binaries are absent",
    )
    parser.add_argument(
        "--expected-arch",
        default="x64",
        choices=sorted(PE_MACHINE_TYPES),
        help="Expected PE machine architecture for all bundled binaries (default: x64)",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Print detailed binary inspection logs",
    )
    args = parser.parse_args()

    success, _ = verify_pe_dependencies(
        args.bundle_dir,
        allow_empty=args.allow_empty,
        verbose=args.verbose,
        expected_arch=args.expected_arch,
    )
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
