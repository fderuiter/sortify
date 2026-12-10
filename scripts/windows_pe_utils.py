"""Shared Windows PE header inspection and DLL harvesting helpers.

Used by both ``smart-autosorter.spec`` during PyInstaller packaging and
``scripts/verify_pe_dependencies.py`` during post-build / CI verification so
architecture checks and debug CRT filtering stay consistent.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path

import pefile

PE_MACHINE_X64 = 0x8664
PE_MACHINE_X86 = 0x014C
PE_MACHINE_ARM64 = 0xAA64

PE_MACHINE_TYPES: dict[str, int] = {
    "x64": PE_MACHINE_X64,
    "x86": PE_MACHINE_X86,
    "arm64": PE_MACHINE_ARM64,
}

PE_MACHINE_ALIASES: dict[str, str] = {
    "x64": "x64",
    "amd64": "x64",
    "x86_64": "x64",
    "x86": "x86",
    "i386": "x86",
    "win32": "x86",
    "arm64": "arm64",
    "aarch64": "arm64",
}

PE_MACHINE_NAMES: dict[int, str] = {
    machine: arch for arch, machine in PE_MACHINE_TYPES.items()
}

# Debug MSVC / UCRT runtimes are non-redistributable and crash on clean installs.
DEBUG_CRT_DLLS: frozenset[str] = frozenset(
    {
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
        "vccorlib140d.dll",
        "vcamp140d.dll",
    }
)

# Catch MSVC debug runtime DLL naming variants (e.g. msvcp140d_*.dll,
# msvcp140_1d.dll, vcruntime140d_threads.dll, mfc140ud.dll) without matching
# release runtimes like msvcp140_atomic_wait.dll or msvcp140_codecvt_ids.dll.
_DEBUG_CRT_DLL_RE = re.compile(
    r"^(?:msvcp|vcruntime|concrt|vcomp|vccorlib|vcamp|mfc|mfcm)\d+"
    r"(?:d(?:_[a-z0-9_]+)?|_[0-9]+d|ud)\.dll$"
)

# Subdirectory names under MSVC/Windows Kits Redist trees that must never be walked.
PRUNED_REDIST_DIR_NAMES: frozenset[str] = frozenset(
    {
        "arm64",
        "x86",
        "onecore",
        "debug",
        "debugcrt",
        "debug_nonredist",
        "spectre",
    }
)

# Standard 64-bit Windows OpenSSL, MSVC Redist, UCRT, and System32 directories.
# C:\Windows\SysWOW64 is intentionally excluded (32-bit x86 binaries).
COMMON_REDIST_DIRS: tuple[str, ...] = (
    r"C:\Program Files\OpenSSL-Win64\bin",
    r"C:\Program Files\OpenSSL\bin",
    r"C:\Program Files\OpenSSL-Win64",
    r"C:\Program Files\OpenSSL",
    r"C:\OpenSSL-Win64\bin",
    r"C:\OpenSSL-Win64",
    r"C:\Program Files\Common Files\SSL",
    r"C:\Program Files\Microsoft Visual Studio\2022\Enterprise\VC\Redist\MSVC",
    r"C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Redist\MSVC",
    r"C:\Program Files\Microsoft Visual Studio\2022\BuildTools\VC\Redist\MSVC",
    r"C:\Program Files (x86)\Microsoft Visual Studio\2019\Enterprise\VC\Redist\MSVC",
    r"C:\Program Files (x86)\Microsoft Visual Studio\2019\Community\VC\Redist\MSVC",
    r"C:\Program Files (x86)\Microsoft Visual Studio\2019\BuildTools\VC\Redist\MSVC",
    r"C:\Program Files (x86)\Windows Kits\10\Redist",
    r"C:\Program Files\Windows Kits\10\Redist",
    r"C:\Windows\System32",
)

# Exact release MSVC / UCRT runtime DLL filenames intended for bundling.
WINDOWS_RELEASE_CRT_DLLS: frozenset[str] = frozenset(
    {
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
    }
)

# Prefix-matched release runtime / OpenSSL / SQLCipher DLL families.
WINDOWS_RELEASE_DLL_PREFIXES: tuple[str, ...] = (
    "api-ms-win-crt-",
    "libcrypto",
    "libssl",
    "sqlcipher",
    "libsqlcipher",
    "sqlite3",
)

WINDOWS_DLL_PATTERNS: tuple[str, ...] = (
    "libcrypto",
    "libssl",
    "sqlcipher",
    "libsqlcipher",
    "sqlite3",
    "msvcp140",
    "vcruntime140",
    "vcruntime140_1",
    "concrt140",
    "vcomp140",
    "ucrtbase",
    "api-ms-win-crt-",
)


def normalize_arch_name(arch: str) -> str:
    """Normalize an architecture string to a canonical key in ``PE_MACHINE_TYPES``."""
    canonical = PE_MACHINE_ALIASES.get(arch.strip().lower())
    if canonical is None:
        supported = ", ".join(sorted(PE_MACHINE_TYPES))
        raise ValueError(
            f"Unsupported PE architecture '{arch}'. Expected one of: {supported}"
        )
    return canonical


def resolve_expected_machine(expected_arch: str = "x64") -> int:
    """Return the PE ``FILE_HEADER.Machine`` integer constant for ``expected_arch``."""
    canonical = normalize_arch_name(expected_arch)
    return PE_MACHINE_TYPES[canonical]


def format_pe_machine(machine: int) -> str:
    """Format a PE ``FILE_HEADER.Machine`` integer for diagnostics."""
    name = PE_MACHINE_NAMES.get(machine, "unknown")
    return f"{name} (0x{machine:04X})"


def is_debug_crt_dll(dll_name: str) -> bool:
    """Return True when ``dll_name`` is a non-redistributable debug CRT DLL."""
    basename = os.path.basename(dll_name.replace("\\", "/")).lower()
    return basename in DEBUG_CRT_DLLS or bool(_DEBUG_CRT_DLL_RE.match(basename))


def is_intended_windows_runtime_dll(dll_name: str) -> bool:
    """Return True when ``dll_name`` is an intended release Windows runtime, OpenSSL, or SQLCipher DLL."""
    basename = os.path.basename(dll_name.replace("\\", "/")).lower()
    if not basename.endswith(".dll") or is_debug_crt_dll(basename):
        return False
    if basename in WINDOWS_RELEASE_CRT_DLLS:
        return True
    return basename.startswith(WINDOWS_RELEASE_DLL_PREFIXES)


def should_prune_redist_dir(dir_name: str) -> bool:
    """Return True when a redistributable subdirectory should be pruned during ``os.walk``."""
    name_lower = dir_name.strip().lower()
    if name_lower in PRUNED_REDIST_DIR_NAMES or name_lower == "syswow64":
        return True
    return any(
        token in name_lower
        for token in ("debug_nonredist", "debugcrt", "spectre", "onecore")
    )


def _has_pruned_path_segment(path_str: str) -> bool:
    """Return True when any path segment is a disallowed architecture/debug directory."""
    normalized = path_str.replace("\\", "/")
    return any(should_prune_redist_dir(part) for part in normalized.split("/") if part)


def inspect_pe_binary(pe_path: Path | str) -> tuple[int, list[str]]:
    """Inspect a PE binary and return ``(machine_type, imported_dlls)``.

    Raises ``ValueError`` if the file lacks the ``MZ`` magic header or a valid
    ``FILE_HEADER.Machine`` integer, and propagates ``pefile`` / ``OSError``
    exceptions so corrupt binaries fail closed.
    """
    path_obj = Path(pe_path)
    with path_obj.open("rb") as fh:
        magic = fh.read(2)
    if magic != b"MZ":
        raise ValueError(f"Invalid PE header (missing MZ magic) in {path_obj}")

    pe = pefile.PE(str(path_obj), fast_load=True)
    try:
        file_header = getattr(pe, "FILE_HEADER", None)
        machine = getattr(file_header, "Machine", None)
        if not isinstance(machine, int):
            raise ValueError(f"Invalid or missing PE FILE_HEADER.Machine in {path_obj}")

        pe.parse_data_directories(
            directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"]]
        )
        imports: list[str] = []
        import_entries = getattr(pe, "DIRECTORY_ENTRY_IMPORT", None)
        if import_entries:
            for entry in import_entries:
                if entry.dll:
                    dll_str = entry.dll.decode("utf-8", errors="ignore").strip().lower()
                    if dll_str:
                        imports.append(dll_str)
        return machine, imports
    finally:
        pe.close()


def read_pe_machine(pe_path: Path | str) -> int:
    """Read and return the PE ``FILE_HEADER.Machine`` integer for ``pe_path``."""
    path_obj = Path(pe_path)
    with path_obj.open("rb") as fh:
        magic = fh.read(2)
    if magic != b"MZ":
        raise ValueError(f"Invalid PE header (missing MZ magic) in {path_obj}")

    pe = pefile.PE(str(path_obj), fast_load=True)
    try:
        file_header = getattr(pe, "FILE_HEADER", None)
        machine = getattr(file_header, "Machine", None)
        if not isinstance(machine, int):
            raise ValueError(f"Invalid or missing PE FILE_HEADER.Machine in {path_obj}")
        return machine
    finally:
        pe.close()


def matches_pe_architecture(pe_path: Path | str, expected_arch: str = "x64") -> bool:
    """Return True if ``pe_path`` is a valid PE binary matching ``expected_arch``."""
    expected_machine = resolve_expected_machine(expected_arch)
    try:
        return read_pe_machine(pe_path) == expected_machine
    except (OSError, ValueError, pefile.PEFormatError):
        return False


def collect_redist_search_dirs(base_dirs: Iterable[str | Path]) -> list[str]:
    """Walk redistributable directories while pruning non-x64 and debug subdirectories."""
    collected: list[str] = []
    seen: set[str] = set()

    def _add_dir(dir_path: str) -> None:
        key = os.path.normcase(os.path.abspath(dir_path))
        if key not in seen:
            seen.add(key)
            collected.append(dir_path)

    for raw_base in base_dirs:
        base_str = str(raw_base)
        if not base_str or _has_pruned_path_segment(base_str):
            continue
        if not os.path.isdir(base_str):
            continue
        _add_dir(base_str)
        for root, dirs, files in os.walk(base_str):
            dirs[:] = [d for d in sorted(dirs) if not should_prune_redist_dir(d)]
            if any(f.lower().endswith(".dll") for f in files):
                _add_dir(root)

    return collected


def harvest_windows_dlls(
    search_dirs: Iterable[str | Path],
    *,
    sqlcipher_dir: str | Path | None = None,
    expected_arch: str = "x64",
    dll_patterns: Iterable[str] | None = None,
) -> list[tuple[str, str]]:
    """Harvest release Windows DLLs matching ``expected_arch`` into ``.`` and ``sqlcipher3``.

    Each candidate DLL is checked against debug CRT exclusions, PE
    ``FILE_HEADER.Machine``, and its PE import table (rejecting any DLL that
    imports a debug CRT runtime) *before* its filename is recorded in
    ``found_dll_names``, so wrong-architecture or debug DLLs never block valid
    target-architecture release DLLs discovered later.
    """
    expected_machine = resolve_expected_machine(expected_arch)
    custom_patterns = (
        tuple(p.lower() for p in dll_patterns) if dll_patterns is not None else None
    )
    found_dll_names: set[str] = set()
    harvested_binaries: list[tuple[str, str]] = []

    def _try_harvest(dll_path: Path, source_label: str) -> None:
        file_lower = dll_path.name.lower()
        if not file_lower.endswith(".dll"):
            return
        if is_debug_crt_dll(file_lower):
            return
        if file_lower in found_dll_names:
            return
        try:
            machine, imports = inspect_pe_binary(dll_path)
        except (OSError, ValueError, pefile.PEFormatError):
            return
        if machine != expected_machine:
            return
        if any(is_debug_crt_dll(imp) for imp in imports):
            return

        abs_path = os.path.abspath(str(dll_path))
        found_dll_names.add(file_lower)
        print(f"Bundling required Windows dependency DLL{source_label}: {abs_path}")
        harvested_binaries.append((abs_path, "."))
        harvested_binaries.append((abs_path, "sqlcipher3"))

    # 1. Check recursively inside the installed sqlcipher3 package directory first.
    if sqlcipher_dir is not None and os.path.isdir(str(sqlcipher_dir)):
        for root, dirs, files in os.walk(str(sqlcipher_dir)):
            dirs[:] = [d for d in sorted(dirs) if not should_prune_redist_dir(d)]
            for filename in sorted(files):
                _try_harvest(Path(root) / filename, " from sqlcipher3 package")

    # 2. Check standard search directories for intended release runtime DLLs.
    for raw_dir in search_dirs:
        dir_str = str(raw_dir)
        if (
            not dir_str
            or _has_pruned_path_segment(dir_str)
            or not os.path.isdir(dir_str)
        ):
            continue
        try:
            files_in_dir = sorted(os.listdir(dir_str))
        except OSError as scan_err:
            print(
                f"Warning: Could not list directory {dir_str} during DLL discovery: {scan_err}"
            )
            continue
        for filename in files_in_dir:
            file_lower = filename.lower()
            if not file_lower.endswith(".dll"):
                continue
            if custom_patterns is None:
                matches_candidate = is_intended_windows_runtime_dll(file_lower)
            else:
                matches_candidate = any(pat in file_lower for pat in custom_patterns)
            if matches_candidate:
                _try_harvest(Path(dir_str) / filename, "")

    return harvested_binaries
