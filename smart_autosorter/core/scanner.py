"""Directory scanning utility and unified ScanFilter."""

import contextlib
import json
import logging
import os
import re
import stat
import threading
from collections.abc import Callable, Iterable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from smart_autosorter.core.link_manager import LinkManager
from smart_autosorter.core.path_utils import is_junction_entry

_DEFAULT_QUARANTINE_DIRS = ("_Quarantine_Staging", "_Compliance_Quarantine")
_INTERNAL_OWNED_DIRS = (".sortify_duplicates", ".sortify_overwritten", ".branches")
DEFAULT_IGNORED_EXTENSIONS = (
    ".crdownload",
    ".tmp",
    ".download",
    ".part",
    ".partial",
    ".opdownload",
    ".aria2",
    ".!qb",
)
SCAN_EXCLUSION_REASONS = (
    "max_depth",
    "ignored_extension",
    "transient_lock",
    "active_write",
    "hidden",
    "protected",
    "app_bundle",
    "package_bundle",
    "project_dir",
    "ignored_dir",
    "sortifyignore",
    "quarantine",
)
_MAX_DIAGNOSTIC_SAMPLES = 3
_DIAGNOSTIC_SUMMARY_LABELS: tuple[tuple[str, str, str], ...] = (
    ("active_write", "active write", "active writes"),
    ("transient_lock", "transient lock", "transient locks"),
    ("ignored_extension", "ignored extension", "ignored extensions"),
    ("hidden", "hidden entry", "hidden entries"),
    ("protected", "protected path", "protected paths"),
    ("app_bundle", "application bundle", "application bundles"),
    ("package_bundle", "macOS document package", "macOS document packages"),
    ("project_dir", "code repository", "code repositories"),
    ("ignored_dir", "ignored directory", "ignored directories"),
    ("sortifyignore", ".sortifyignore rule", ".sortifyignore rules"),
    ("quarantine", "quarantine folder", "quarantine folders"),
)
MACOS_PACKAGE_SUFFIXES: tuple[str, ...] = (
    ".app",
    ".rtfd",
    ".pages",
    ".numbers",
    ".key",
    ".photoslibrary",
    ".fcpbundle",
    ".logicx",
    ".xcodeproj",
    ".xcworkspace",
    ".bundle",
    ".framework",
    ".playground",
    ".sparsebundle",
)
PROJECT_SENTINELS: tuple[str, ...] = (
    ".git",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "node_modules",
    "venv",
)
_ROOT_PROJECT_SENTINELS: tuple[str, ...] = (
    ".git",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "go.mod",
)
PROJECT_DIR_NAMES: frozenset[str] = frozenset({".git", "node_modules", "venv"})
SORTIFYIGNORE_FILENAME = ".sortifyignore"
_ACTIVE_SCAN_FILTER: ContextVar["ScanFilter | None"] = ContextVar(
    "_ACTIVE_SCAN_FILTER", default=None
)
_LAST_SCAN_DIAGNOSTICS: ContextVar[dict[str, Any] | None] = ContextVar(
    "_LAST_SCAN_DIAGNOSTICS", default=None
)
_MAX_DEPTH_PROBE_FILE_CAP = 500
_MAX_DEPTH_PROBE_ENTRY_CAP = 1000


class ScanDiagnostics:
    """Structured tracker for files and directories skipped by ScanFilter rules."""

    def __init__(self, effective_max_depth: int | None = None) -> None:
        self.effective_max_depth: int | None = effective_max_depth
        self._counts: dict[str, int] = dict.fromkeys(SCAN_EXCLUSION_REASONS, 0)
        self._samples: dict[str, list[str]] = {k: [] for k in SCAN_EXCLUSION_REASONS}
        self._quarantine_files: int = 0
        self._max_depth_files: int = 0
        self._max_depth_files_capped: bool = False
        self._max_depth_probe_entries: int = 0

    def reset(self, effective_max_depth: int | None = None) -> None:
        """Clear recorded exclusion counts and samples for a new scan pass."""
        self.effective_max_depth = effective_max_depth
        for key in SCAN_EXCLUSION_REASONS:
            self._counts[key] = 0
            self._samples[key].clear()
        self._quarantine_files = 0
        self._max_depth_files = 0
        self._max_depth_files_capped = False
        self._max_depth_probe_entries = 0

    def record_quarantine_files(self, count: int) -> None:
        """Add the number of held files discovered inside a skipped quarantine folder."""
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            self._quarantine_files += count

    def _record_max_depth_files(
        self,
        count: int,
        *,
        capped: bool = False,
        entries_visited: int = 0,
    ) -> None:
        """Add bounded nested-file count discovered inside depth-skipped subfolders."""
        if isinstance(count, int) and not isinstance(count, bool) and count > 0:
            self._max_depth_files += count
        if (
            isinstance(entries_visited, int)
            and not isinstance(entries_visited, bool)
            and entries_visited > 0
        ):
            self._max_depth_probe_entries += entries_visited
        if capped:
            self._max_depth_files_capped = True

    @property
    def quarantine_files(self) -> int:
        """Return total count of held files inside skipped quarantine folders."""
        return self._quarantine_files

    def record(self, reason: str, sample: str | None = None) -> None:
        """Increment exclusion count for reason and retain up to three sample names."""
        if reason not in self._counts:
            return
        self._counts[reason] += 1
        if sample:
            clean_sample = str(sample).strip()
            bucket = self._samples[reason]
            if (
                clean_sample
                and clean_sample not in bucket
                and len(bucket) < _MAX_DIAGNOSTIC_SAMPLES
            ):
                bucket.append(clean_sample)

    def merge(self, other: "ScanDiagnostics | dict[str, Any] | None") -> None:
        """Merge counts and samples from another ScanDiagnostics instance or dict."""
        if other is None:
            return
        if isinstance(other, ScanDiagnostics):
            if self.effective_max_depth is None:
                self.effective_max_depth = other.effective_max_depth
            self._quarantine_files += other._quarantine_files
            self._max_depth_files += other._max_depth_files
            self._max_depth_probe_entries += other._max_depth_probe_entries
            if other._max_depth_files_capped:
                self._max_depth_files_capped = True
            for key in SCAN_EXCLUSION_REASONS:
                self._counts[key] += other._counts[key]
                for item in other._samples[key]:
                    if (
                        item not in self._samples[key]
                        and len(self._samples[key]) < _MAX_DIAGNOSTIC_SAMPLES
                    ):
                        self._samples[key].append(item)
            return
        if isinstance(other, dict):
            if (
                self.effective_max_depth is None
                and other.get("effective_max_depth") is not None
            ):
                self.effective_max_depth = other.get("effective_max_depth")
            raw_q_files = other.get("quarantine_files", 0)
            if isinstance(raw_q_files, int) and not isinstance(raw_q_files, bool):
                self._quarantine_files += max(0, raw_q_files)
            raw_md_files = other.get("max_depth_files", 0)
            if isinstance(raw_md_files, int) and not isinstance(raw_md_files, bool):
                self._max_depth_files += max(0, raw_md_files)
            if bool(other.get("max_depth_files_capped", False)):
                self._max_depth_files_capped = True
            other_samples = other.get("samples")
            for key in SCAN_EXCLUSION_REASONS:
                raw_val = other.get(key, 0)
                if isinstance(raw_val, int) and not isinstance(raw_val, bool):
                    self._counts[key] += raw_val
                if isinstance(other_samples, dict):
                    for item in other_samples.get(key) or ():
                        s_item = str(item).strip()
                        if (
                            s_item
                            and s_item not in self._samples[key]
                            and len(self._samples[key]) < _MAX_DIAGNOSTIC_SAMPLES
                        ):
                            self._samples[key].append(s_item)

    @property
    def total_excluded(self) -> int:
        """Return total count of excluded entries across all filter categories."""
        return sum(self._counts.values())

    def to_dict(self) -> dict[str, Any]:
        """Serialize structured exclusion diagnostics to a JSON-ready dictionary."""
        return {
            "max_depth": self._counts["max_depth"],
            "ignored_extension": self._counts["ignored_extension"],
            "transient_lock": self._counts["transient_lock"],
            "active_write": self._counts["active_write"],
            "hidden": self._counts["hidden"],
            "protected": self._counts["protected"],
            "app_bundle": self._counts["app_bundle"],
            "package_bundle": self._counts["package_bundle"],
            "project_dir": self._counts["project_dir"],
            "ignored_dir": self._counts["ignored_dir"],
            "sortifyignore": self._counts["sortifyignore"],
            "quarantine": self._counts["quarantine"],
            "quarantine_files": self._quarantine_files,
            "max_depth_files": self._max_depth_files,
            "max_depth_files_capped": self._max_depth_files_capped,
            "total_excluded": self.total_excluded,
            "effective_max_depth": self.effective_max_depth,
            "samples": {k: list(v) for k, v in self._samples.items()},
        }


def get_last_scan_diagnostics() -> dict[str, Any]:
    """Return a copy of structured exclusion diagnostics from the most recent scan."""
    current = _LAST_SCAN_DIAGNOSTICS.get()
    if not isinstance(current, dict):
        return ScanDiagnostics().to_dict()
    diag = ScanDiagnostics(effective_max_depth=current.get("effective_max_depth"))
    diag.merge(current)
    return diag.to_dict()


def format_scan_diagnostics_items(diag: dict[str, Any] | None) -> list[str]:
    """Return formatted non-zero scan filter exclusion category descriptions."""
    if not isinstance(diag, dict) or int(diag.get("total_excluded") or 0) <= 0:
        return []
    samples_map = diag.get("samples") if isinstance(diag.get("samples"), dict) else {}
    eff_depth = diag.get("effective_max_depth")
    parts: list[str] = []

    depth_count = int(diag.get("max_depth") or 0)
    if depth_count > 0:
        noun = "subfolder" if depth_count == 1 else "subfolders"
        s_list = (samples_map or {}).get("max_depth") or []
        nested_files = int(diag.get("max_depth_files") or 0)
        nested_capped = bool(diag.get("max_depth_files_capped", False))
        nested_part = ""
        if nested_files > 0 or nested_capped:
            if nested_capped:
                nested_part = f"{nested_files}+ nested files"
            else:
                nf_word = "nested file" if nested_files == 1 else "nested files"
                nested_part = f"{nested_files} {nf_word}"
        depth_note = (
            f"at Max Scan Depth {eff_depth}"
            if eff_depth is not None
            else "due to Max Scan Depth"
        )
        if s_list and nested_part:
            parts.append(
                f"{depth_count} {noun} ({', '.join(s_list)}; {nested_part}, {depth_note})"
            )
        elif s_list:
            parts.append(f"{depth_count} {noun} ({', '.join(s_list)} {depth_note})")
        elif nested_part:
            parts.append(f"{depth_count} {noun} ({nested_part}, {depth_note})")
        else:
            parts.append(f"{depth_count} {noun} ({depth_note})")

    quarantine_files = int(diag.get("quarantine_files") or 0)
    for key, singular, plural in _DIAGNOSTIC_SUMMARY_LABELS:
        count = int(diag.get(key) or 0)
        if count > 0:
            noun = singular if count == 1 else plural
            s_list = (samples_map or {}).get(key) or []
            if key == "quarantine" and quarantine_files > 0:
                held_word = "held file" if quarantine_files == 1 else "held files"
                held_part = f"{quarantine_files} {held_word}"
                if s_list:
                    detail = f" ({', '.join(s_list)}; {held_part})"
                else:
                    detail = f" ({held_part})"
            else:
                detail = f" ({', '.join(s_list)})" if s_list else ""
            parts.append(f"{count} {noun}{detail}")

    return parts


def format_scan_diagnostics_summary(diag: dict[str, Any] | None) -> str:
    """Format non-zero scan filter exclusion counts into a concise human summary."""
    return ", ".join(format_scan_diagnostics_items(diag))


@contextlib.contextmanager
def active_scan_filter(scan_filter: "ScanFilter"):
    """Temporarily bind a ScanFilter for nested get_files_recursively calls."""
    token = _ACTIVE_SCAN_FILTER.set(scan_filter)
    try:
        yield scan_filter
    finally:
        _ACTIVE_SCAN_FILTER.reset(token)


def _normalize_quarantine_dir_prefix(raw_name: str) -> str:
    """Extract top-level directory name for quarantine scan exclusion."""
    cleaned = str(raw_name or "").replace("\\", "/").strip().strip("/")
    if not cleaned:
        return ""
    return cleaned.split("/")[0].strip()


def _load_settings_snapshot(
    *, load_disk_when_active: bool = True
) -> tuple[Any, dict[str, Any] | None]:
    """Load active AppSettings._instance and optional persisted settings.json payload."""
    active_inst: Any = None
    disk_data: dict[str, Any] | None = None
    try:
        from smart_autosorter.config import AppSettings, get_app_dir

        active_inst = getattr(AppSettings, "_instance", None)
        if active_inst is not None and not load_disk_when_active:
            return active_inst, None

        settings_path = get_app_dir() / "settings.json"
        if settings_path.exists():
            with open(settings_path, encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                disk_data = loaded
    except (OSError, ValueError, TypeError) as exc:
        logging.debug("Could not read scanner settings snapshot: %s", exc)
    return active_inst, disk_data


def _get_quarantine_ignore_prefixes(
    settings: Any = None,
    *,
    _snapshot: tuple[Any, dict[str, Any] | None] | None = None,
) -> tuple[str, ...]:
    """Return quarantine directory prefixes that must never be scanned or re-sorted."""
    prefixes: list[str] = list(_DEFAULT_QUARANTINE_DIRS)
    active_inst, disk_data = (
        _snapshot
        if _snapshot is not None
        else _load_settings_snapshot(load_disk_when_active=True)
    )
    raw_candidates = (
        getattr(settings, "QUARANTINE_DIR_NAME", "") if settings is not None else "",
        getattr(active_inst, "QUARANTINE_DIR_NAME", "")
        if active_inst is not None
        else "",
        disk_data.get("QUARANTINE_DIR_NAME", "") if disk_data is not None else "",
    )
    for raw_q in raw_candidates:
        norm_q = _normalize_quarantine_dir_prefix(raw_q)
        if norm_q and norm_q not in prefixes:
            prefixes.append(norm_q)
    return tuple(prefixes)


def _is_quarantine_entry_name(name: str, ignore_prefixes: tuple[str, ...]) -> bool:
    """Return True if directory/entry name belongs to internal staging, backup, or compliance quarantine."""
    if name in _INTERNAL_OWNED_DIRS:
        return True
    if name.startswith(("_Quarantine_Staging", "_Compliance_Quarantine")):
        return True
    return name in ignore_prefixes


def _norm_boundary_path(path_str: str) -> str:
    """Normalize a path for boundary-aware prefix comparison."""
    expanded = os.path.expanduser(str(path_str))
    return os.path.normcase(os.path.normpath(os.path.abspath(expanded)))


def _is_same_or_under(candidate_abs: str, parent_abs: str) -> bool:
    """Return True when candidate_abs equals parent_abs or resides beneath it."""
    cand = _norm_boundary_path(candidate_abs)
    par = _norm_boundary_path(parent_abs)
    if cand == par:
        return True
    prefix = par if par.endswith(os.sep) else par + os.sep
    if cand.startswith(prefix):
        return True
    try:
        if os.path.exists(candidate_abs) and os.path.exists(parent_abs):
            rc = os.path.normcase(os.path.realpath(candidate_abs))
            rp = os.path.normcase(os.path.realpath(parent_abs))
            if rc == rp:
                return True
            rprefix = rp if rp.endswith(os.sep) else rp + os.sep
            if rc.startswith(rprefix):
                return True
    except OSError:
        pass
    return False


_ACTIVE_COMPANION_DOWNLOAD_EXTS: tuple[str, ...] = (
    ".crdownload",
    ".download",
    ".part",
    ".partial",
    ".opdownload",
    ".aria2",
    ".!qb",
)
_OFFICE_LOCK_SUFFIXES: frozenset[str] = frozenset(
    {
        ".doc",
        ".docx",
        ".docm",
        ".dot",
        ".dotx",
        ".xls",
        ".xlsx",
        ".xlsm",
        ".ppt",
        ".pptx",
        ".pptm",
        ".rtf",
    }
)


def _is_transient_lock_name(name: str) -> bool:
    """Return True when entry name matches Office (~$*) or LibreOffice (.~lock.*#) lock patterns."""
    if not name:
        return False
    return name.startswith("~$") or (name.startswith(".~lock.") and name.endswith("#"))


def _lock_companion_candidates(
    filename_lower: str,
    stem_lower: str,
    suffix_lower: str,
    *,
    allow_any_word_slice: bool,
) -> tuple[str, ...]:
    """Return lowercased Office or LibreOffice lock filenames corresponding to filename_lower."""
    candidates = [f"~${filename_lower}", f".~lock.{filename_lower}#"]
    if allow_any_word_slice or suffix_lower in _OFFICE_LOCK_SUFFIXES:
        if len(stem_lower) == 7:
            candidates.append(f"~${stem_lower[1:]}{suffix_lower}")
        elif len(stem_lower) >= 8:
            candidates.append(f"~${stem_lower[2:]}{suffix_lower}")
    return tuple(candidates)


def _matches_lock_companion(
    entry_lower: str,
    filename_lower: str,
    stem_lower: str,
    suffix_lower: str,
    *,
    allow_any_word_slice: bool,
) -> bool:
    """Return True when entry_lower is an Office or LibreOffice lock file for filename_lower."""
    return entry_lower in _lock_companion_candidates(
        filename_lower,
        stem_lower,
        suffix_lower,
        allow_any_word_slice=allow_any_word_slice,
    )


def _build_dir_sibling_index(
    entry_names: Iterable[str],
) -> tuple[frozenset[str], tuple[str, ...]]:
    """Build a per-directory lowercased name set and active-download companion tuple."""
    lower_names: set[str] = set()
    download_companions: list[str] = []
    for name in entry_names:
        lower = name.lower()
        if lower in lower_names:
            continue
        lower_names.add(lower)
        if any(lower.endswith(ext) for ext in _ACTIVE_COMPANION_DOWNLOAD_EXTS):
            download_companions.append(lower)
    return (frozenset(lower_names), tuple(download_companions))


def _matches_companion_in_index(
    filename: str,
    is_zero_byte: bool,
    companion_all_exts: Sequence[str],
    sibling_index: tuple[frozenset[str], tuple[str, ...]],
) -> bool:
    """Match companion download and Office lock files against a cached directory sibling index."""
    lower_names, download_companions = sibling_index
    filename_lower = filename.lower()
    stem, suffix = os.path.splitext(filename)
    stem_lower = stem.lower()
    suffix_lower = suffix.lower()

    direct_exts = (
        companion_all_exts if is_zero_byte else _ACTIVE_COMPANION_DOWNLOAD_EXTS
    )
    for ext in direct_exts:
        cand = f"{filename_lower}{ext}"
        if cand != filename_lower and cand in lower_names:
            return True

    for cand in _lock_companion_candidates(
        filename_lower,
        stem_lower,
        suffix_lower,
        allow_any_word_slice=is_zero_byte,
    ):
        if cand != filename_lower and cand in lower_names:
            return True

    if is_zero_byte and stem_lower:
        for ext in _ACTIVE_COMPANION_DOWNLOAD_EXTS:
            cand = f"{stem_lower}{ext}"
            if cand != filename_lower and cand in lower_names:
                return True
        stem_prefix = f"{stem_lower}."
        for entry_lower in download_companions:
            if entry_lower != filename_lower and entry_lower.startswith(stem_prefix):
                return True
    return False


def has_active_companion_file(
    path_str: str | os.PathLike[str],
    ignored_extensions: Sequence[str] | None = None,
) -> bool:
    """Return True when path_str has an active sibling download or lock companion file."""
    if not path_str:
        return False
    abs_path = os.path.abspath(os.fspath(path_str))
    try:
        st = os.stat(abs_path)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False

    filename = os.path.basename(abs_path)
    if not filename or _is_transient_lock_name(filename):
        return False

    parent_dir = os.path.dirname(abs_path) or "."
    filename_lower = filename.lower()
    stem, suffix = os.path.splitext(filename)
    stem_lower = stem.lower()
    suffix_lower = suffix.lower()
    is_zero_byte = st.st_size == 0

    all_exts: list[str] = list(_ACTIVE_COMPANION_DOWNLOAD_EXTS)
    for raw_ext in ignored_extensions or DEFAULT_IGNORED_EXTENSIONS:
        if not isinstance(raw_ext, str):
            continue
        clean_ext = raw_ext.strip().lower()
        if not clean_ext:
            continue
        if not clean_ext.startswith("."):
            clean_ext = f".{clean_ext}"
        if clean_ext not in all_exts:
            all_exts.append(clean_ext)

    direct_sidecars = {
        f"{filename_lower}{ext}"
        for ext in (all_exts if is_zero_byte else _ACTIVE_COMPANION_DOWNLOAD_EXTS)
    }
    zero_byte_stem_sidecars = (
        {f"{stem_lower}{ext}" for ext in _ACTIVE_COMPANION_DOWNLOAD_EXTS if stem_lower}
        if is_zero_byte
        else set()
    )

    try:
        with os.scandir(parent_dir) as entries:
            for entry in entries:
                if entry.name == filename:
                    continue
                entry_lower = entry.name.lower()
                if entry_lower == filename_lower:
                    continue
                if entry_lower in direct_sidecars:
                    return True
                if _matches_lock_companion(
                    entry_lower,
                    filename_lower,
                    stem_lower,
                    suffix_lower,
                    allow_any_word_slice=is_zero_byte,
                ):
                    return True
                if is_zero_byte and stem_lower:
                    if entry_lower in zero_byte_stem_sidecars:
                        return True
                    if entry_lower.startswith(f"{stem_lower}.") and any(
                        entry_lower.endswith(ext)
                        for ext in _ACTIVE_COMPANION_DOWNLOAD_EXTS
                    ):
                        return True
    except OSError:
        return False
    return False


def _glob_to_regex_body(pattern: str) -> str:
    """Translate a forward-slash glob pattern into a safe non-backtracking regex body."""
    out: list[str] = []
    idx = 0
    length = len(pattern)
    while idx < length:
        ch = pattern[idx]
        if ch == "\\" and idx + 1 < length:
            out.append(re.escape(pattern[idx + 1]))
            idx += 2
            continue
        if pattern.startswith("**/", idx):
            out.append("(?:.+/)?")
            idx += 3
            continue
        if pattern.startswith("/**", idx):
            out.append("(?:/.*)?")
            idx += 3
            continue
        if pattern.startswith("**", idx):
            out.append(".*")
            idx += 2
            continue
        if ch == "*":
            out.append("[^/]*")
            idx += 1
            continue
        if ch == "?":
            out.append("[^/]")
            idx += 1
            continue
        if ch == "[":
            end_idx = idx + 1
            if end_idx < length and pattern[end_idx] in ("!", "^"):
                end_idx += 1
            if end_idx < length and pattern[end_idx] == "]":
                end_idx += 1
            while end_idx < length and pattern[end_idx] != "]":
                end_idx += 1
            if end_idx < length:
                inner = pattern[idx + 1 : end_idx]
                if "/" not in inner:
                    if inner.startswith("!"):
                        inner = "^" + inner[1:]
                    candidate_cls = f"[{inner}]"
                    try:
                        re.compile(candidate_cls)
                        out.append(candidate_cls)
                        idx = end_idx + 1
                        continue
                    except re.error:
                        pass
            out.append(re.escape(ch))
            idx += 1
            continue
        out.append(re.escape(ch))
        idx += 1
    return "".join(out)


def _compile_ignored_dir_rule(
    raw_pattern: str,
) -> tuple[bool, re.Pattern[str]] | None:
    """Compile a relative IGNORED_DIRS entry into (anchored, regex)."""
    cleaned = str(raw_pattern or "").strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.lstrip("/")
    if not cleaned:
        return None
    flags = re.IGNORECASE if os.name == "nt" else 0
    if cleaned in ("**", "**/"):
        return (False, re.compile("^.+$", flags))
    if not cleaned.endswith("/**"):
        cleaned = cleaned.rstrip("/")
    if not cleaned or cleaned == ".":
        return None
    parts = [seg for seg in cleaned.strip("/").split("/") if seg]
    if not parts or any(seg == ".." for seg in parts):
        return None
    anchored = "/" in cleaned
    body = _glob_to_regex_body(cleaned)
    if anchored:
        return (True, re.compile(f"^{body}(?:/.*)?$", flags))
    return (False, re.compile(f"^{body}$", flags))


def _parse_sortifyignore_line(
    raw_line: str,
) -> tuple[bool, bool, bool, re.Pattern[str]] | None:
    """Parse one .sortifyignore line into (negated, dir_only, anchored, regex)."""
    line = raw_line.rstrip("\r\n")
    while line.endswith(" ") and not line.endswith(r"\ "):
        line = line[:-1]
    if not line.startswith(r"\ "):
        line = line.lstrip(" \t")
    if not line or line.startswith("#"):
        return None

    negated = False
    if line.startswith("!"):
        negated = True
        line = line[1:].strip()
    elif line.startswith((r"\!", r"\#")):
        line = line[1:]

    while line.startswith("./"):
        line = line[2:]
    if not line:
        return None

    anchored = line.startswith("/")
    if anchored:
        line = line.lstrip("/")
    dir_only = line.endswith("/") and not line.endswith(r"\/")
    if dir_only:
        line = line.rstrip("/")
    if not line or line == ".":
        return None

    if "/" in line:
        anchored = True
    flags = re.IGNORECASE if os.name == "nt" else 0
    body = _glob_to_regex_body(line)
    return (negated, dir_only, anchored, re.compile(f"^{body}$", flags))


def _read_persisted_scanner_options(
    *, _snapshot: tuple[Any, dict[str, Any] | None] | None = None
) -> tuple[list[str], bool, bool]:
    """Read IGNORED_DIRS, PROTECT_PROJECT_DIRS, and RESPECT_SORTIFYIGNORE from active or persisted settings."""
    active_inst, disk_data = (
        _snapshot
        if _snapshot is not None
        else _load_settings_snapshot(load_disk_when_active=False)
    )
    if active_inst is not None:
        raw_dirs = getattr(active_inst, "IGNORED_DIRS", None)
        valid_dirs = isinstance(raw_dirs, (list, tuple, set))
        raw_proj = getattr(active_inst, "PROTECT_PROJECT_DIRS", None)
        raw_resp = getattr(active_inst, "RESPECT_SORTIFYIGNORE", None)
    elif disk_data is not None:
        raw_dirs = disk_data.get("IGNORED_DIRS")
        valid_dirs = isinstance(raw_dirs, list)
        raw_proj = disk_data.get("PROTECT_PROJECT_DIRS")
        raw_resp = disk_data.get("RESPECT_SORTIFYIGNORE")
    else:
        return [], True, True
    ignored_dirs = (
        [str(d) for d in raw_dirs if isinstance(d, str) and d]
        if valid_dirs and isinstance(raw_dirs, (list, tuple, set))
        else []
    )
    return (
        ignored_dirs,
        raw_proj if isinstance(raw_proj, bool) else True,
        raw_resp if isinstance(raw_resp, bool) else True,
    )


def _has_info_plist(dir_abs: str) -> bool:
    contents_dir = os.path.join(dir_abs, "Contents")
    return os.path.isdir(contents_dir) and os.path.lexists(
        os.path.join(contents_dir, "Info.plist")
    )


def _has_sentinel(dir_abs: str) -> bool:
    return any(os.path.lexists(os.path.join(dir_abs, s)) for s in PROJECT_SENTINELS)


def _has_root_sentinel(dir_abs: str) -> bool:
    return any(
        os.path.lexists(os.path.join(dir_abs, s)) for s in _ROOT_PROJECT_SENTINELS
    )


_SortifyIgnoreRule = tuple[bool, bool, bool, re.Pattern[str]]
_SortifyIgnoreStackEntry = tuple[int, tuple[_SortifyIgnoreRule, ...]]


@dataclass(frozen=True, slots=True)
class _ProtectedPathRule:
    """Pre-normalized protected path boundary for fast traversal checks."""

    norm: str
    prefix: str
    real_norm: str | None
    real_prefix: str


class _OpenWriteState:
    """Scan-scoped lazy open-write handle snapshot state."""

    __slots__ = ("has_open_write_handle_fn", "is_patched", "loaded", "snapshot")

    def __init__(
        self,
        has_open_write_handle_fn: Callable[[str], bool],
        *,
        is_patched: bool,
    ) -> None:
        self.has_open_write_handle_fn = has_open_write_handle_fn
        self.is_patched = is_patched
        self.loaded = False
        self.snapshot: frozenset[tuple[int, int]] | None = None


@dataclass(frozen=True, slots=True)
class _ScanDirContext:
    """Immutable scan-scoped and directory-scoped state propagated through recursive scans."""

    base_abs: str
    base_norm: str
    protected_entries: tuple[_ProtectedPathRule, ...]
    open_write_state: _OpenWriteState
    dir_abs: str
    dir_norm: str
    dir_norm_prefix: str
    dir_real_norm: str | None
    dir_real_prefix: str
    dir_protected_entries: tuple[_ProtectedPathRule, ...]
    rel_parts: tuple[str, ...]
    rel_prefix: str
    sortifyignore_stack: tuple[_SortifyIgnoreStackEntry, ...]
    sortifyignore_sub_prefixes: tuple[str, ...]


def _protected_entry_under_dir(
    rule: _ProtectedPathRule,
    dir_norm_prefix: str,
    dir_real_prefix: str,
) -> bool:
    """Return True when a protected path rule lies strictly beneath the given directory."""
    if rule.norm.startswith(dir_norm_prefix):
        return True
    if (
        rule.real_norm is not None
        and dir_real_prefix
        and rule.real_norm.startswith(dir_real_prefix)
    ):
        return True
    return False


class ScanFilter:
    """Unified path filter enforcing PROTECTED_PATHS, IGNORED_EXTENSIONS, macOS package bundles, project sentinels, IGNORED_DIRS, .sortifyignore, quarantine, hidden files, and scan depth."""

    def __init__(
        self,
        protected_paths: list[str] | tuple[str, ...] | None = None,
        ignored_extensions: list[str] | tuple[str, ...] | None = None,
        quarantine_prefixes: tuple[str, ...] | None = None,
        include_hidden: bool = False,
        max_depth: int | None = None,
        base_dir: str | None = None,
        ignored_dirs: list[str] | tuple[str, ...] | None = None,
        protect_project_dirs: bool = True,
        respect_sortifyignore: bool = True,
    ) -> None:
        self.base_dir = os.path.abspath(base_dir) if base_dir else None
        self.include_hidden = bool(include_hidden)
        self.max_depth = int(max_depth) if max_depth is not None else None
        self.protect_project_dirs = bool(protect_project_dirs)
        self.respect_sortifyignore = bool(respect_sortifyignore)
        self.quarantine_prefixes = (
            tuple(quarantine_prefixes)
            if quarantine_prefixes is not None
            else _get_quarantine_ignore_prefixes()
        )

        raw_exts = (
            DEFAULT_IGNORED_EXTENSIONS
            if ignored_extensions is None
            else ignored_extensions
        )
        norm_exts: list[str] = []
        for ext in raw_exts:
            if not isinstance(ext, str):
                continue
            cleaned = ext.strip().lower()
            if not cleaned:
                continue
            if not cleaned.startswith("."):
                cleaned = f".{cleaned}"
            if cleaned not in norm_exts:
                norm_exts.append(cleaned)
        self.ignored_extensions: tuple[str, ...] = tuple(norm_exts)
        companion_exts: list[str] = list(_ACTIVE_COMPANION_DOWNLOAD_EXTS)
        for ext in self.ignored_extensions or DEFAULT_IGNORED_EXTENSIONS:
            if ext not in companion_exts:
                companion_exts.append(ext)
        self._companion_all_exts: tuple[str, ...] = tuple(companion_exts)

        resolved_protected: list[str] = []
        for raw_p in protected_paths or ():
            if not raw_p or not str(raw_p).strip():
                continue
            p_str = os.path.expanduser(str(raw_p).strip())
            if os.path.isabs(p_str):
                candidates = [os.path.abspath(p_str)]
            elif self.base_dir:
                candidates = [
                    os.path.abspath(os.path.join(self.base_dir, p_str)),
                    os.path.abspath(p_str),
                ]
            else:
                candidates = [os.path.abspath(p_str)]
            for cand in candidates:
                if cand not in resolved_protected:
                    resolved_protected.append(cand)
        self.protected_paths: tuple[str, ...] = tuple(resolved_protected)
        self._raw_protected_names: tuple[str, ...] = tuple(
            str(p).strip().strip("/\\")
            for p in (protected_paths or ())
            if p and not os.path.isabs(os.path.expanduser(str(p).strip()))
        )
        self.diagnostics = ScanDiagnostics(effective_max_depth=self.max_depth)

        norm_ignored_dirs: list[str] = []
        compiled_ignored: list[tuple[bool, re.Pattern[str]]] = []
        for raw_dir in ignored_dirs or ():
            if not isinstance(raw_dir, str) or not raw_dir.strip():
                continue
            compiled = _compile_ignored_dir_rule(raw_dir)
            if compiled is not None:
                norm_ignored_dirs.append(raw_dir.strip())
                compiled_ignored.append(compiled)
        self.ignored_dirs: tuple[str, ...] = tuple(norm_ignored_dirs)
        self._compiled_ignored_dirs: tuple[tuple[bool, re.Pattern[str]], ...] = tuple(
            compiled_ignored
        )
        self._cache_lock = threading.Lock()
        self._plist_bundle_cache: dict[str, bool] = {}
        self._project_sentinel_cache: dict[str, bool] = {}
        self._root_project_sentinel_cache: dict[str, bool] = {}
        self._sortifyignore_cache: dict[
            str, tuple[tuple[bool, bool, bool, re.Pattern[str]], ...]
        ] = {}
        self._snapshot_lock = threading.Lock()
        self._dir_sibling_cache: dict[str, tuple[frozenset[str], tuple[str, ...]]] = {}
        self._open_write_snapshot: frozenset[tuple[int, int]] | None = None
        self._open_write_snapshot_loaded: bool = False

    @classmethod
    def from_settings(
        cls,
        settings: Any = None,
        base_dir: str | None = None,
        include_hidden: bool = False,
        max_depth: int | None = None,
    ) -> "ScanFilter":
        """Build a ScanFilter from an AppSettings/Settings object or duck-typed mock."""
        prot: list[str] = []
        ignored_exts: list[str] | tuple[str, ...] | None = None
        ignored_dirs: list[str] = []
        protect_project_dirs = True
        respect_sortifyignore = True
        eff_max_depth = max_depth

        if settings is not None:
            raw_prot = getattr(settings, "PROTECTED_PATHS", None)
            if isinstance(raw_prot, (list, tuple, set)):
                prot = [str(p) for p in raw_prot if p]

            raw_exts = getattr(settings, "IGNORED_EXTENSIONS", None)
            if isinstance(raw_exts, (list, tuple, set)):
                ignored_exts = list(raw_exts)

            raw_ignored_dirs = getattr(settings, "IGNORED_DIRS", None)
            if isinstance(raw_ignored_dirs, (list, tuple, set)):
                ignored_dirs = [
                    str(d) for d in raw_ignored_dirs if isinstance(d, str) and d
                ]

            raw_protect_proj = getattr(settings, "PROTECT_PROJECT_DIRS", None)
            if isinstance(raw_protect_proj, bool):
                protect_project_dirs = raw_protect_proj

            raw_respect_ignore = getattr(settings, "RESPECT_SORTIFYIGNORE", None)
            if isinstance(raw_respect_ignore, bool):
                respect_sortifyignore = raw_respect_ignore

            if eff_max_depth is None:
                cfg_depth = getattr(settings, "SCAN_MAX_DEPTH", None)
                if isinstance(cfg_depth, int) and not isinstance(cfg_depth, bool):
                    eff_max_depth = cfg_depth
            q_prefixes = _get_quarantine_ignore_prefixes(settings=settings)
        else:
            snapshot = _load_settings_snapshot(load_disk_when_active=True)
            ignored_dirs, protect_project_dirs, respect_sortifyignore = (
                _read_persisted_scanner_options(_snapshot=snapshot)
            )
            q_prefixes = _get_quarantine_ignore_prefixes(
                settings=None, _snapshot=snapshot
            )
        return cls(
            protected_paths=prot,
            ignored_extensions=ignored_exts,
            quarantine_prefixes=q_prefixes,
            include_hidden=include_hidden,
            max_depth=eff_max_depth,
            base_dir=base_dir,
            ignored_dirs=ignored_dirs,
            protect_project_dirs=protect_project_dirs,
            respect_sortifyignore=respect_sortifyignore,
        )

    @staticmethod
    def _all_segments(path_str: str) -> tuple[str, ...]:
        cleaned = str(path_str).replace("\\", "/").strip("/")
        return tuple(seg for seg in cleaned.split("/") if seg and seg != ".")

    def _scoped_relative_parts(
        self, path_str: str, base_dir: str | None = None
    ) -> tuple[str, ...] | None:
        """Return path segments relative to base_dir, or None when path_str is an external absolute path."""
        eff_base = os.path.abspath(base_dir) if base_dir else self.base_dir
        if not os.path.isabs(path_str):
            return self._all_segments(path_str)
        if eff_base and _is_same_or_under(path_str, eff_base):
            try:
                rel = os.path.relpath(os.path.abspath(path_str), eff_base)
            except ValueError:
                return None
            if rel in (".", ""):
                return ()
            return self._all_segments(rel)
        return None

    def _full_segments(
        self, path_str: str, base_dir: str | None = None
    ) -> tuple[str, ...]:
        """Return all path segments for path_str, resolving relative paths against base_dir."""
        eff_base = os.path.abspath(base_dir) if base_dir else self.base_dir
        expanded = os.path.expanduser(str(path_str))
        if not os.path.isabs(expanded) and eff_base:
            full_path = os.path.abspath(os.path.join(eff_base, expanded))
        else:
            full_path = expanded
        return self._all_segments(full_path)

    def is_protected(self, path_str: str, base_dir: str | None = None) -> bool:
        """Return True when path_str is inside or equal to any configured PROTECTED_PATHS."""
        if not path_str:
            return False
        eff_base = os.path.abspath(base_dir) if base_dir else self.base_dir
        abs_cand = (
            os.path.abspath(os.path.expanduser(path_str))
            if os.path.isabs(os.path.expanduser(path_str)) or not eff_base
            else os.path.abspath(os.path.join(eff_base, path_str))
        )
        for prot in self.protected_paths:
            if _is_same_or_under(abs_cand, prot):
                return True
        if eff_base and self._raw_protected_names:
            for rel_name in self._raw_protected_names:
                prot_in_base = os.path.abspath(os.path.join(eff_base, rel_name))
                if _is_same_or_under(abs_cand, prot_in_base):
                    return True
        return False

    def _resolve_abs_path(self, path_str: str, base_dir: str | None = None) -> str:
        eff_base = os.path.abspath(base_dir) if base_dir else self.base_dir
        expanded = os.path.expanduser(str(path_str))
        if os.path.isabs(expanded) or not eff_base:
            return os.path.abspath(expanded)
        return os.path.abspath(os.path.join(eff_base, expanded))

    def _probe_cached_dir(
        self,
        dir_abs: str,
        cache: dict[str, bool],
        probe: Callable[[str], bool],
        *,
        norm_key: str | None = None,
    ) -> bool:
        key = norm_key if norm_key is not None else _norm_boundary_path(dir_abs)
        with self._cache_lock:
            cached = cache.get(key)
        if cached is not None:
            return cached
        matched = False
        try:
            if os.path.isdir(dir_abs):
                matched = bool(probe(dir_abs))
        except OSError:
            matched = False
        with self._cache_lock:
            cache[key] = matched
        return matched

    def _load_sortifyignore_rules(
        self,
        dir_abs: str,
        *,
        norm_key: str | None = None,
    ) -> tuple[tuple[bool, bool, bool, re.Pattern[str]], ...]:
        key = norm_key if norm_key is not None else _norm_boundary_path(dir_abs)
        with self._cache_lock:
            cached = self._sortifyignore_cache.get(key)
        if cached is not None:
            return cached
        rules: list[tuple[bool, bool, bool, re.Pattern[str]]] = []
        ignore_file = os.path.join(dir_abs, SORTIFYIGNORE_FILENAME)
        try:
            if os.path.isfile(ignore_file) and not os.path.islink(ignore_file):
                with open(ignore_file, encoding="utf-8", errors="replace") as fh:
                    for raw_line in fh:
                        parsed = _parse_sortifyignore_line(raw_line)
                        if parsed is not None:
                            rules.append(parsed)
        except OSError:
            pass
        result = tuple(rules)
        with self._cache_lock:
            self._sortifyignore_cache[key] = result
        return result

    def _bundle_exclusion_reason(
        self, path_str: str, base_dir: str | None = None
    ) -> str | None:
        """Return 'app_bundle' for .app bundles, 'package_bundle' for other macOS packages, or None."""
        if not path_str:
            return None
        abs_p = self._resolve_abs_path(path_str, base_dir=base_dir)
        parts = self._full_segments(path_str, base_dir=base_dir)
        for idx, part in enumerate(parts):
            lower_part = part.lower()
            if lower_part.endswith(MACOS_PACKAGE_SUFFIXES):
                if (
                    idx < len(parts) - 1
                    or not os.path.exists(abs_p)
                    or os.path.isdir(abs_p)
                ):
                    return (
                        "app_bundle"
                        if lower_part.endswith(".app")
                        else "package_bundle"
                    )
            if (
                idx > 0
                and idx < len(parts) - 1
                and lower_part == "contents"
                and parts[idx + 1].lower() == "info.plist"
            ):
                parent_part = parts[idx - 1].lower()
                return (
                    "app_bundle" if parent_part.endswith(".app") else "package_bundle"
                )

        eff_base = os.path.abspath(base_dir) if base_dir else self.base_dir
        if eff_base and _is_same_or_under(abs_p, eff_base):
            scoped = self._scoped_relative_parts(abs_p, base_dir=eff_base)
            if scoped is not None:
                if not scoped:
                    if self._probe_cached_dir(
                        eff_base, self._plist_bundle_cache, _has_info_plist
                    ):
                        return (
                            "app_bundle"
                            if os.path.basename(eff_base.rstrip("/\\"))
                            .lower()
                            .endswith(".app")
                            else "package_bundle"
                        )
                    return None
                for idx in range(len(scoped)):
                    cand_dir = os.path.join(eff_base, *scoped[: idx + 1])
                    if idx < len(scoped) - 1 or os.path.isdir(cand_dir):
                        if self._probe_cached_dir(
                            cand_dir, self._plist_bundle_cache, _has_info_plist
                        ):
                            return (
                                "app_bundle"
                                if scoped[idx].lower().endswith(".app")
                                else "package_bundle"
                            )
                return None

        curr = abs_p if os.path.isdir(abs_p) else os.path.dirname(abs_p)
        while curr:
            if self._probe_cached_dir(curr, self._plist_bundle_cache, _has_info_plist):
                return (
                    "app_bundle"
                    if os.path.basename(curr.rstrip("/\\")).lower().endswith(".app")
                    else "package_bundle"
                )
            parent = os.path.dirname(curr)
            if parent == curr:
                break
            curr = parent
        return None

    def is_package_bundle(self, path_str: str, base_dir: str | None = None) -> bool:
        """Return True when path_str is a macOS package bundle (suffix or Contents/Info.plist) or nested inside one."""
        return self._bundle_exclusion_reason(path_str, base_dir=base_dir) is not None

    def is_app_bundle(self, path_str: str, base_dir: str | None = None) -> bool:
        """Return True when path_str is a macOS package/.app bundle directory or nested inside one."""
        return self.is_package_bundle(path_str, base_dir=base_dir)

    def is_project_dir(self, path_str: str, base_dir: str | None = None) -> bool:
        """Return True when PROTECT_PROJECT_DIRS is active and path_str is or resides inside a sentinel-guarded project."""
        if not path_str or not self.protect_project_dirs:
            return False
        abs_p = self._resolve_abs_path(path_str, base_dir=base_dir)
        eff_base = os.path.abspath(base_dir) if base_dir else self.base_dir

        if eff_base and _is_same_or_under(abs_p, eff_base):
            base_name = os.path.basename(eff_base.rstrip("/\\")).lower()
            if base_name in PROJECT_DIR_NAMES:
                return True
            if self._probe_cached_dir(
                eff_base, self._root_project_sentinel_cache, _has_root_sentinel
            ):
                return True
            scoped = self._scoped_relative_parts(abs_p, base_dir=eff_base)
            if not scoped:
                return False
            for idx, seg in enumerate(scoped):
                cand_dir = os.path.join(eff_base, *scoped[: idx + 1])
                is_last = idx == len(scoped) - 1
                if seg.lower() in PROJECT_DIR_NAMES:
                    if (
                        not is_last
                        or not os.path.exists(cand_dir)
                        or os.path.isdir(cand_dir)
                    ):
                        return True
                if not is_last or os.path.isdir(cand_dir):
                    if self._probe_cached_dir(
                        cand_dir, self._project_sentinel_cache, _has_sentinel
                    ):
                        return True
            return False

        parts = self._full_segments(path_str, base_dir=base_dir)
        for idx, seg in enumerate(parts):
            if seg.lower() in PROJECT_DIR_NAMES:
                if (
                    idx < len(parts) - 1
                    or not os.path.exists(abs_p)
                    or os.path.isdir(abs_p)
                ):
                    return True
        if os.path.isdir(abs_p) and self._probe_cached_dir(
            abs_p, self._project_sentinel_cache, _has_sentinel
        ):
            return True
        return False

    def is_ignored_dir(self, path_str: str, base_dir: str | None = None) -> bool:
        """Return True when path_str matches or resides inside any configured IGNORED_DIRS pattern."""
        if not path_str or not self._compiled_ignored_dirs:
            return False
        abs_p = self._resolve_abs_path(path_str, base_dir=base_dir)
        eff_base = os.path.abspath(base_dir) if base_dir else self.base_dir
        trailing_slash = str(path_str).endswith(("/", "\\"))

        scoped = self._scoped_relative_parts(path_str, base_dir=eff_base)
        if scoped is not None:
            if not scoped:
                root_name = os.path.basename(abs_p.rstrip("/\\"))
                if root_name:
                    for anchored, pattern_re in self._compiled_ignored_dirs:
                        if not anchored and pattern_re.match(root_name):
                            return True
                return False
            if os.path.exists(abs_p):
                dir_depth = len(scoped) if os.path.isdir(abs_p) else len(scoped) - 1
            else:
                leaf = scoped[-1]
                dir_depth = (
                    len(scoped)
                    if trailing_slash or "." not in leaf
                    else len(scoped) - 1
                )
            for depth_idx in range(1, dir_depth + 1):
                rel_dir = "/".join(scoped[:depth_idx])
                dir_name = scoped[depth_idx - 1]
                for anchored, pattern_re in self._compiled_ignored_dirs:
                    target = rel_dir if anchored else dir_name
                    if pattern_re.match(target):
                        return True
            return False

        parts = self._full_segments(path_str, base_dir=base_dir)
        if not parts:
            return False
        if os.path.exists(abs_p):
            dir_depth = len(parts) if os.path.isdir(abs_p) else len(parts) - 1
        else:
            dir_depth = (
                len(parts) if trailing_slash or "." not in parts[-1] else len(parts) - 1
            )
        for seg in parts[:dir_depth]:
            for anchored, pattern_re in self._compiled_ignored_dirs:
                if not anchored and pattern_re.match(seg):
                    return True
        return False

    def is_sortifyignored(
        self,
        path_str: str,
        base_dir: str | None = None,
        *,
        is_dir: bool | None = None,
    ) -> bool:
        """Return True when path_str is .sortifyignore itself or matched by active .sortifyignore rules."""
        if not path_str:
            return False
        basename = os.path.basename(str(path_str).rstrip("/\\"))
        if basename == SORTIFYIGNORE_FILENAME:
            return True
        if not self.respect_sortifyignore:
            return False

        abs_p = self._resolve_abs_path(path_str, base_dir=base_dir)
        eff_base = os.path.abspath(base_dir) if base_dir else self.base_dir
        if is_dir is not None:
            target_is_dir = bool(is_dir)
        elif os.path.exists(abs_p):
            target_is_dir = os.path.isdir(abs_p)
        else:
            target_is_dir = str(path_str).endswith(("/", "\\"))

        if eff_base and _is_same_or_under(abs_p, eff_base):
            scoped = self._scoped_relative_parts(abs_p, base_dir=eff_base)
            if scoped:
                rule_sources: list[
                    tuple[int, tuple[tuple[bool, bool, bool, re.Pattern[str]], ...]]
                ] = []
                root_rules = self._load_sortifyignore_rules(eff_base)
                if root_rules:
                    rule_sources.append((0, root_rules))
                for idx in range(1, len(scoped)):
                    anc_dir = os.path.join(eff_base, *scoped[:idx])
                    anc_rules = self._load_sortifyignore_rules(anc_dir)
                    if anc_rules:
                        rule_sources.append((idx, anc_rules))
                if not rule_sources:
                    return False

                for k in range(1, len(scoped) + 1):
                    prefix_is_dir = True if k < len(scoped) else target_is_dir
                    seg_name = scoped[k - 1]
                    matched_state: bool | None = None
                    for src_depth, rules in rule_sources:
                        if src_depth >= k:
                            continue
                        rel_sub = "/".join(scoped[src_depth:k])
                        for negated, dir_only, anchored, regex in rules:
                            if dir_only and not prefix_is_dir:
                                continue
                            did_match = (
                                bool(regex.match(rel_sub))
                                if anchored
                                else bool(regex.match(seg_name) or regex.match(rel_sub))
                            )
                            if did_match:
                                matched_state = not negated
                    if k < len(scoped) and matched_state is True:
                        return True
                    if k == len(scoped):
                        return bool(matched_state)
                return False

        parent_dir = os.path.dirname(abs_p)
        if not parent_dir or parent_dir == abs_p:
            return False
        local_rules = self._load_sortifyignore_rules(parent_dir)
        if not local_rules:
            return False
        leaf_name = os.path.basename(abs_p)
        matched_state = None
        for negated, dir_only, _anchored, regex in local_rules:
            if dir_only and not target_is_dir:
                continue
            if regex.match(leaf_name):
                matched_state = not negated
        return bool(matched_state)

    def _path_exclusion_reason(
        self,
        path_str: str,
        base_dir: str | None = None,
        *,
        is_dir: bool | None = None,
        include_quarantine: bool = True,
        check_hidden: bool = True,
        check_depth: bool = False,
    ) -> str | None:
        if self.is_protected(path_str, base_dir=base_dir):
            return "protected"
        bundle_reason = self._bundle_exclusion_reason(path_str, base_dir=base_dir)
        if bundle_reason is not None:
            return bundle_reason
        if self.is_project_dir(path_str, base_dir=base_dir):
            return "project_dir"
        if self.is_ignored_dir(path_str, base_dir=base_dir):
            return "ignored_dir"
        if self.is_sortifyignored(path_str, base_dir=base_dir, is_dir=is_dir):
            return "sortifyignore"
        if include_quarantine and self.is_quarantine(path_str, base_dir=base_dir):
            return "quarantine"
        if check_hidden and self.is_hidden(path_str, base_dir=base_dir):
            return "hidden"
        if self.has_ignored_extension(path_str, base_dir=base_dir):
            return "ignored_extension"
        if self.is_transient_lock(path_str, base_dir=base_dir):
            return "transient_lock"
        if is_dir is not True and self.is_actively_written(path_str, base_dir=base_dir):
            return "active_write"
        if check_depth and self.exceeds_max_depth(path_str, base_dir=base_dir):
            return "max_depth"
        return None

    def should_preserve_dir(self, path_str: str, base_dir: str | None = None) -> bool:
        """Return True when directory path_str must not be deleted during empty-folder cleanup."""
        if not path_str:
            return False
        return (
            self._path_exclusion_reason(
                path_str,
                base_dir=base_dir,
                is_dir=True,
                include_quarantine=False,
                check_hidden=False,
                check_depth=False,
            )
            is not None
        )

    def has_ignored_extension(self, path_str: str, base_dir: str | None = None) -> bool:
        """Return True when any scoped segment (or basename) ends with one of IGNORED_EXTENSIONS."""
        return self.matched_ignored_extension(path_str, base_dir=base_dir) is not None

    def matched_ignored_extension(
        self, path_str: str, base_dir: str | None = None
    ) -> str | None:
        """Return the matched ignored extension for path_str relative to base_dir, or None."""
        if not path_str or not self.ignored_extensions:
            return None
        scoped = self._scoped_relative_parts(path_str, base_dir=base_dir)
        segments = (
            scoped
            if scoped is not None
            else (os.path.basename(str(path_str).rstrip("/\\")),)
        )
        for seg in segments:
            lower_name = seg.lower()
            for ext in self.ignored_extensions:
                if lower_name.endswith(ext):
                    return ext
        return None

    def is_transient_lock(self, path_str: str, base_dir: str | None = None) -> bool:
        """Return True when any scoped segment (or basename) matches a transient lock pattern (~$* or .~lock.*#)."""
        if not path_str:
            return False
        scoped = self._scoped_relative_parts(path_str, base_dir=base_dir)
        if scoped is not None:
            return any(_is_transient_lock_name(part) for part in scoped)
        name = os.path.basename(str(path_str).rstrip("/\\"))
        return _is_transient_lock_name(name)

    def refresh_active_write_snapshots(self) -> None:
        """Clear cached directory sibling indices and open write handle snapshots."""
        with self._snapshot_lock:
            self._dir_sibling_cache.clear()
            self._open_write_snapshot = None
            self._open_write_snapshot_loaded = False

    def _seed_dir_siblings(
        self,
        dir_abs: str,
        entry_names: Iterable[str],
        *,
        norm_key: str | None = None,
    ) -> tuple[frozenset[str], tuple[str, ...]]:
        """Seed the per-directory sibling index cache from an already-completed scandir."""
        key = norm_key if norm_key is not None else _norm_boundary_path(dir_abs)
        sibling_index = _build_dir_sibling_index(entry_names)
        with self._snapshot_lock:
            self._dir_sibling_cache[key] = sibling_index
        return sibling_index

    def _get_dir_siblings(
        self, parent_dir: str
    ) -> tuple[frozenset[str], tuple[str, ...]] | None:
        """Return the cached sibling index for parent_dir, scanning lazily on cache miss."""
        norm_key = _norm_boundary_path(parent_dir)
        with self._snapshot_lock:
            cached = self._dir_sibling_cache.get(norm_key)
            if cached is not None:
                return cached
            try:
                with os.scandir(parent_dir) as entries:
                    sibling_index = _build_dir_sibling_index(e.name for e in entries)
            except OSError:
                return None
            self._dir_sibling_cache[norm_key] = sibling_index
            return sibling_index

    def _get_open_write_snapshot(self) -> frozenset[tuple[int, int]] | None:
        """Lazily build and cache the open write handle (st_dev, st_ino) snapshot."""
        from smart_autosorter.core.resilient_file_ops import snapshot_open_write_handles

        with self._snapshot_lock:
            if not self._open_write_snapshot_loaded:
                self._open_write_snapshot = snapshot_open_write_handles()
                self._open_write_snapshot_loaded = True
            return self._open_write_snapshot

    def _has_active_companion_for_stat(self, abs_p: str, st: os.stat_result) -> bool:
        filename = os.path.basename(abs_p)
        if not filename or _is_transient_lock_name(filename):
            return False
        parent_dir = os.path.dirname(abs_p) or "."
        sibling_index = self._get_dir_siblings(parent_dir)
        if sibling_index is None:
            return False
        return _matches_companion_in_index(
            filename,
            st.st_size == 0,
            self._companion_all_exts,
            sibling_index,
        )

    def _has_open_write_handle_for_stat(self, abs_p: str, st: os.stat_result) -> bool:
        import smart_autosorter.core.resilient_file_ops as rfo

        if rfo.has_open_write_handle is not rfo._DEFAULT_HAS_OPEN_WRITE_HANDLE:
            return rfo.has_open_write_handle(abs_p)
        snapshot = self._get_open_write_snapshot()
        if snapshot is None:
            return rfo.has_open_write_handle(abs_p)
        return (st.st_dev, st.st_ino) in snapshot

    def has_active_companion_file(self, path_str: str) -> bool:
        """Return True when path_str has an active sibling download or lock companion file."""
        if not path_str:
            return False
        abs_p = os.path.abspath(os.fspath(path_str))
        try:
            st = os.stat(abs_p)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        return self._has_active_companion_for_stat(abs_p, st)

    def has_open_write_handle(self, path_str: str, base_dir: str | None = None) -> bool:
        """Return True when a regular non-symlink file has an active open write handle."""
        if not path_str:
            return False
        abs_p = self._resolve_abs_path(path_str, base_dir=base_dir)
        try:
            st = os.lstat(abs_p)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        return self._has_open_write_handle_for_stat(abs_p, st)

    def is_actively_written(self, path_str: str, base_dir: str | None = None) -> bool:
        """Return True when a regular non-symlink file has an active companion file or open write handle."""
        if not path_str:
            return False
        abs_p = self._resolve_abs_path(path_str, base_dir=base_dir)
        try:
            st = os.lstat(abs_p)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        if self._has_active_companion_for_stat(abs_p, st):
            return True
        return self._has_open_write_handle_for_stat(abs_p, st)

    def is_quarantine(self, path_str: str, base_dir: str | None = None) -> bool:
        """Return True when path_str belongs to a staging or compliance quarantine folder."""
        if not path_str:
            return False
        parts = self._full_segments(path_str, base_dir=base_dir)
        return any(
            _is_quarantine_entry_name(part, self.quarantine_prefixes) for part in parts
        )

    def is_hidden(self, path_str: str, base_dir: str | None = None) -> bool:
        """Return True when hidden files are excluded and any scoped segment starts with '.'."""
        if self.include_hidden:
            return False
        scoped = self._scoped_relative_parts(path_str, base_dir=base_dir)
        if scoped is not None:
            return any(
                part.startswith(".") and part not in (".", "..") for part in scoped
            )
        name = os.path.basename(str(path_str).rstrip("/\\"))
        return name.startswith(".") and name not in (".", "..")

    def exceeds_max_depth(
        self, rel_file_path: str, base_dir: str | None = None
    ) -> bool:
        """Return True when file nesting depth inside base_dir exceeds max_depth (depth 0 = top-level file)."""
        if self.max_depth is None:
            return False
        scoped = self._scoped_relative_parts(rel_file_path, base_dir=base_dir)
        if not scoped:
            return False
        file_depth = max(0, len(scoped) - 1)
        return file_depth > self.max_depth

    def _guarded_subdir_reason(
        self, dir_abs: str, base_dir: str | None = None
    ) -> str | None:
        if self.is_project_dir(dir_abs, base_dir=base_dir):
            return "project_dir"
        if self.is_ignored_dir(dir_abs, base_dir=base_dir):
            return "ignored_dir"
        if self.is_sortifyignored(dir_abs, base_dir=base_dir, is_dir=True):
            return "sortifyignore"
        return None

    def _is_guarded_subdir(self, dir_abs: str, base_dir: str | None = None) -> bool:
        return self._guarded_subdir_reason(dir_abs, base_dir=base_dir) is not None

    def _dir_descent_exclusion(
        self,
        dir_abs_path: str,
        dir_rel_path: str,
        current_depth: int | None = None,
        base_dir: str | None = None,
    ) -> tuple[str, str] | None:
        name = os.path.basename(dir_rel_path.rstrip("/\\"))
        abs_leaf = os.path.basename(dir_abs_path.rstrip("/\\"))
        if not self.include_hidden and name.startswith("."):
            return ("hidden", name)
        if _is_quarantine_entry_name(name, self.quarantine_prefixes):
            return ("quarantine", name)
        if self.is_protected(dir_abs_path, base_dir=base_dir):
            return ("protected", name)
        matched_ext = self.matched_ignored_extension(dir_abs_path, base_dir=base_dir)
        if matched_ext is None and abs_leaf != name:
            matched_ext = self.matched_ignored_extension(name)
        if matched_ext is not None:
            return ("ignored_extension", matched_ext)
        if self.is_transient_lock(dir_abs_path, base_dir=base_dir) or (
            abs_leaf != name and _is_transient_lock_name(name)
        ):
            return ("transient_lock", name)
        lower_name = name.lower()
        if lower_name.endswith(MACOS_PACKAGE_SUFFIXES):
            return (
                "app_bundle" if lower_name.endswith(".app") else "package_bundle",
                name,
            )
        bundle_reason = self._bundle_exclusion_reason(dir_abs_path, base_dir=base_dir)
        if bundle_reason is not None:
            return (bundle_reason, name)
        guarded_reason = self._guarded_subdir_reason(dir_abs_path, base_dir=base_dir)
        if guarded_reason is not None:
            return (guarded_reason, name)
        if (
            current_depth is not None
            and self.max_depth is not None
            and current_depth >= self.max_depth
        ):
            return ("max_depth", dir_rel_path.replace("\\", "/"))
        return None

    def _file_entry_exclusion(
        self,
        entry_abs_path: str,
        entry_name: str,
        base_dir: str | None = None,
        *,
        check_package_suffix: bool = False,
    ) -> tuple[str, str] | None:
        if self.is_protected(entry_abs_path, base_dir=base_dir):
            return ("protected", entry_name)
        if check_package_suffix and entry_name.lower().endswith(MACOS_PACKAGE_SUFFIXES):
            return (
                "app_bundle"
                if entry_name.lower().endswith(".app")
                else "package_bundle",
                entry_name,
            )
        if (
            ext := self.matched_ignored_extension(entry_abs_path, base_dir=base_dir)
        ) is not None:
            return ("ignored_extension", ext)
        if self.is_transient_lock(entry_abs_path, base_dir=base_dir):
            return ("transient_lock", entry_name)
        if self.is_sortifyignored(entry_abs_path, base_dir=base_dir, is_dir=False):
            return ("sortifyignore", entry_name)
        if not check_package_suffix and self.is_actively_written(
            entry_abs_path, base_dir=base_dir
        ):
            return ("active_write", entry_name)
        return None

    def _build_protected_rules(self, base_abs: str) -> tuple[_ProtectedPathRule, ...]:
        if not self.protected_paths and not self._raw_protected_names:
            return ()
        candidates: list[str] = list(self.protected_paths)
        if base_abs and self._raw_protected_names:
            for rel_name in self._raw_protected_names:
                prot_in_base = os.path.abspath(os.path.join(base_abs, rel_name))
                if prot_in_base not in candidates:
                    candidates.append(prot_in_base)
        rules: list[_ProtectedPathRule] = []
        seen_norms: set[tuple[str, str | None]] = set()
        for prot_abs in candidates:
            p_norm = _norm_boundary_path(prot_abs)
            p_prefix = p_norm if p_norm.endswith(os.sep) else p_norm + os.sep
            p_real_norm: str | None = None
            p_real_prefix = ""
            try:
                if os.path.exists(prot_abs):
                    p_real_norm = os.path.normcase(os.path.realpath(prot_abs))
                    p_real_prefix = (
                        p_real_norm
                        if p_real_norm.endswith(os.sep)
                        else p_real_norm + os.sep
                    )
            except OSError:
                p_real_norm = None
                p_real_prefix = ""
            dedup_key = (p_norm, p_real_norm)
            if dedup_key not in seen_norms:
                seen_norms.add(dedup_key)
                rules.append(
                    _ProtectedPathRule(
                        norm=p_norm,
                        prefix=p_prefix,
                        real_norm=p_real_norm,
                        real_prefix=p_real_prefix,
                    )
                )
        return tuple(rules)

    def _build_scan_dir_context(self, base: str, rel_path: str = "") -> _ScanDirContext:
        import smart_autosorter.core.resilient_file_ops as rfo

        base_abs = os.path.abspath(base)
        base_norm = _norm_boundary_path(base_abs)
        rel_parts = self._all_segments(rel_path) if rel_path else ()
        rel_prefix = "/".join(rel_parts)
        dir_abs = os.path.join(base_abs, *rel_parts) if rel_parts else base_abs
        dir_norm = _norm_boundary_path(dir_abs) if rel_parts else base_norm
        dir_norm_prefix = dir_norm if dir_norm.endswith(os.sep) else dir_norm + os.sep

        protected_entries = self._build_protected_rules(base_abs)
        dir_real_norm: str | None = None
        dir_real_prefix = ""
        if protected_entries and any(
            rule.real_norm is not None for rule in protected_entries
        ):
            try:
                if os.path.exists(dir_abs):
                    dir_real_norm = os.path.normcase(os.path.realpath(dir_abs))
                    dir_real_prefix = (
                        dir_real_norm
                        if dir_real_norm.endswith(os.sep)
                        else dir_real_norm + os.sep
                    )
            except OSError:
                dir_real_norm = None
                dir_real_prefix = ""
        dir_protected_entries = (
            tuple(
                rule
                for rule in protected_entries
                if _protected_entry_under_dir(rule, dir_norm_prefix, dir_real_prefix)
            )
            if protected_entries
            else ()
        )

        stack: list[_SortifyIgnoreStackEntry] = []
        sub_prefixes: list[str] = []
        if self.respect_sortifyignore:
            root_rules = self._load_sortifyignore_rules(base_abs, norm_key=base_norm)
            if root_rules:
                stack.append((0, root_rules))
                sub_prefixes.append(rel_prefix)
            for idx in range(1, len(rel_parts) + 1):
                anc_dir = os.path.join(base_abs, *rel_parts[:idx])
                anc_rules = self._load_sortifyignore_rules(anc_dir)
                if anc_rules:
                    stack.append((idx, anc_rules))
                    sub_prefixes.append("/".join(rel_parts[idx:]))

        open_write_fn = rfo.has_open_write_handle
        open_write_state = _OpenWriteState(
            open_write_fn,
            is_patched=open_write_fn is not rfo._DEFAULT_HAS_OPEN_WRITE_HANDLE,
        )
        return _ScanDirContext(
            base_abs=base_abs,
            base_norm=base_norm,
            protected_entries=protected_entries,
            open_write_state=open_write_state,
            dir_abs=dir_abs,
            dir_norm=dir_norm,
            dir_norm_prefix=dir_norm_prefix,
            dir_real_norm=dir_real_norm,
            dir_real_prefix=dir_real_prefix,
            dir_protected_entries=dir_protected_entries,
            rel_parts=rel_parts,
            rel_prefix=rel_prefix,
            sortifyignore_stack=tuple(stack),
            sortifyignore_sub_prefixes=tuple(sub_prefixes),
        )

    def _descend_scan_dir_context(
        self,
        ctx: _ScanDirContext,
        entry_name: str,
        entry_abs_path: str,
    ) -> _ScanDirContext:
        child_rel_parts = (*ctx.rel_parts, entry_name)
        child_rel_prefix = (
            f"{ctx.rel_prefix}/{entry_name}" if ctx.rel_prefix else entry_name
        )
        norm_name = os.path.normcase(entry_name)
        child_dir_norm = ctx.dir_norm_prefix + norm_name
        child_dir_norm_prefix = child_dir_norm + os.sep

        if ctx.dir_protected_entries:
            if ctx.dir_real_prefix:
                child_dir_real_norm: str | None = ctx.dir_real_prefix + norm_name
                child_dir_real_prefix = child_dir_real_norm + os.sep
            else:
                child_dir_real_norm = None
                child_dir_real_prefix = ""
            child_dir_protected_entries = tuple(
                rule
                for rule in ctx.dir_protected_entries
                if _protected_entry_under_dir(
                    rule, child_dir_norm_prefix, child_dir_real_prefix
                )
            )
        else:
            child_dir_real_norm = None
            child_dir_real_prefix = ""
            child_dir_protected_entries = ()

        if ctx.sortifyignore_stack:
            child_sub_prefixes = tuple(
                f"{p}/{entry_name}" if p else entry_name
                for p in ctx.sortifyignore_sub_prefixes
            )
        else:
            child_sub_prefixes = ()

        child_stack = ctx.sortifyignore_stack
        if self.respect_sortifyignore:
            child_rules = self._load_sortifyignore_rules(
                entry_abs_path, norm_key=child_dir_norm
            )
            if child_rules:
                child_stack = (*child_stack, (len(child_rel_parts), child_rules))
                child_sub_prefixes = (*child_sub_prefixes, "")

        return _ScanDirContext(
            base_abs=ctx.base_abs,
            base_norm=ctx.base_norm,
            protected_entries=ctx.protected_entries,
            open_write_state=ctx.open_write_state,
            dir_abs=entry_abs_path,
            dir_norm=child_dir_norm,
            dir_norm_prefix=child_dir_norm_prefix,
            dir_real_norm=child_dir_real_norm,
            dir_real_prefix=child_dir_real_prefix,
            dir_protected_entries=child_dir_protected_entries,
            rel_parts=child_rel_parts,
            rel_prefix=child_rel_prefix,
            sortifyignore_stack=child_stack,
            sortifyignore_sub_prefixes=child_sub_prefixes,
        )

    def _is_protected_in_context(
        self,
        entry_abs_path: str,
        entry_name: str,
        ctx: _ScanDirContext,
        *,
        is_link: bool,
    ) -> bool:
        if not ctx.protected_entries:
            return False
        if not is_link:
            if not ctx.dir_protected_entries:
                return False
            norm_name = os.path.normcase(entry_name)
            cand_norm = ctx.dir_norm_prefix + norm_name
            cand_real = ctx.dir_real_prefix + norm_name if ctx.dir_real_prefix else None
            for rule in ctx.dir_protected_entries:
                if cand_norm == rule.norm or cand_norm.startswith(rule.prefix):
                    return True
                if (
                    cand_real is not None
                    and rule.real_norm is not None
                    and (
                        cand_real == rule.real_norm
                        or cand_real.startswith(rule.real_prefix)
                    )
                ):
                    return True
            return False

        cand_norm = ctx.dir_norm_prefix + os.path.normcase(entry_name)
        has_real_rule = False
        for rule in ctx.protected_entries:
            if cand_norm == rule.norm or cand_norm.startswith(rule.prefix):
                return True
            if rule.real_norm is not None:
                has_real_rule = True
        if has_real_rule:
            try:
                if os.path.exists(entry_abs_path):
                    cand_real_link = os.path.normcase(os.path.realpath(entry_abs_path))
                    for rule in ctx.protected_entries:
                        if rule.real_norm is not None and (
                            cand_real_link == rule.real_norm
                            or cand_real_link.startswith(rule.real_prefix)
                        ):
                            return True
            except OSError:
                pass
        return False

    def _matched_ignored_extension_name(self, name: str) -> str | None:
        if not self.ignored_extensions or not name:
            return None
        lower_name = name.lower()
        for ext in self.ignored_extensions:
            if lower_name.endswith(ext):
                return ext
        return None

    def _is_sortifyignored_in_context(
        self,
        entry_name: str,
        ctx: _ScanDirContext,
        *,
        is_dir: bool,
    ) -> bool:
        if entry_name == SORTIFYIGNORE_FILENAME:
            return True
        if not self.respect_sortifyignore or not ctx.sortifyignore_stack:
            return False
        matched_state: bool | None = None
        for (_src_depth, rules), sub_prefix in zip(
            ctx.sortifyignore_stack, ctx.sortifyignore_sub_prefixes, strict=True
        ):
            rel_sub = f"{sub_prefix}/{entry_name}" if sub_prefix else entry_name
            for negated, dir_only, anchored, regex in rules:
                if dir_only and not is_dir:
                    continue
                if anchored:
                    did_match = regex.match(rel_sub) is not None
                elif sub_prefix:
                    did_match = (
                        regex.match(entry_name) is not None
                        or regex.match(rel_sub) is not None
                    )
                else:
                    did_match = regex.match(entry_name) is not None
                if did_match:
                    matched_state = not negated
        return bool(matched_state)

    def _has_open_write_handle_in_context(
        self,
        entry_abs_path: str,
        st: os.stat_result,
        ctx: _ScanDirContext,
    ) -> bool:
        state = ctx.open_write_state
        if state.is_patched:
            return state.has_open_write_handle_fn(entry_abs_path)
        if not state.loaded:
            state.snapshot = self._get_open_write_snapshot()
            state.loaded = True
        if state.snapshot is None:
            return state.has_open_write_handle_fn(entry_abs_path)
        return (st.st_dev, st.st_ino) in state.snapshot

    def _is_actively_written_in_context(
        self,
        entry: os.DirEntry[str],
        ctx: _ScanDirContext,
        sibling_index: tuple[frozenset[str], tuple[str, ...]],
    ) -> bool:
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode):
            return False
        filename = entry.name
        if (
            filename
            and not _is_transient_lock_name(filename)
            and _matches_companion_in_index(
                filename,
                st.st_size == 0,
                self._companion_all_exts,
                sibling_index,
            )
        ):
            return True
        return self._has_open_write_handle_in_context(entry.path, st, ctx)

    def _dir_descent_exclusion_in_context(
        self,
        dir_abs_path: str,
        entry_name: str,
        ctx: _ScanDirContext,
        *,
        current_depth: int | None = None,
    ) -> tuple[str, str] | None:
        if not self.include_hidden and entry_name.startswith("."):
            return ("hidden", entry_name)
        if _is_quarantine_entry_name(entry_name, self.quarantine_prefixes):
            return ("quarantine", entry_name)
        if self._is_protected_in_context(dir_abs_path, entry_name, ctx, is_link=False):
            return ("protected", entry_name)
        matched_ext = self._matched_ignored_extension_name(entry_name)
        if matched_ext is not None:
            return ("ignored_extension", matched_ext)
        if _is_transient_lock_name(entry_name):
            return ("transient_lock", entry_name)
        lower_name = entry_name.lower()
        if lower_name.endswith(MACOS_PACKAGE_SUFFIXES):
            return (
                "app_bundle" if lower_name.endswith(".app") else "package_bundle",
                entry_name,
            )
        child_norm_key = ctx.dir_norm_prefix + os.path.normcase(entry_name)
        if self._probe_cached_dir(
            dir_abs_path,
            self._plist_bundle_cache,
            _has_info_plist,
            norm_key=child_norm_key,
        ):
            return ("package_bundle", entry_name)
        if self.protect_project_dirs and (
            lower_name in PROJECT_DIR_NAMES
            or self._probe_cached_dir(
                dir_abs_path,
                self._project_sentinel_cache,
                _has_sentinel,
                norm_key=child_norm_key,
            )
        ):
            return ("project_dir", entry_name)
        if self._compiled_ignored_dirs:
            rel_dir = f"{ctx.rel_prefix}/{entry_name}" if ctx.rel_prefix else entry_name
            for anchored, pattern_re in self._compiled_ignored_dirs:
                target = rel_dir if anchored else entry_name
                if pattern_re.match(target):
                    return ("ignored_dir", entry_name)
        if self._is_sortifyignored_in_context(entry_name, ctx, is_dir=True):
            return ("sortifyignore", entry_name)
        if (
            current_depth is not None
            and self.max_depth is not None
            and current_depth >= self.max_depth
        ):
            rel_dir = f"{ctx.rel_prefix}/{entry_name}" if ctx.rel_prefix else entry_name
            return ("max_depth", rel_dir)
        return None

    def _file_entry_exclusion_in_context(
        self,
        entry: os.DirEntry[str],
        ctx: _ScanDirContext,
        sibling_index: tuple[frozenset[str], tuple[str, ...]],
        *,
        check_package_suffix: bool = False,
    ) -> tuple[str, str] | None:
        entry_name = entry.name
        if self._is_protected_in_context(
            entry.path, entry_name, ctx, is_link=check_package_suffix
        ):
            return ("protected", entry_name)
        if check_package_suffix:
            lower_name = entry_name.lower()
            if lower_name.endswith(MACOS_PACKAGE_SUFFIXES):
                return (
                    "app_bundle" if lower_name.endswith(".app") else "package_bundle",
                    entry_name,
                )
        if (ext := self._matched_ignored_extension_name(entry_name)) is not None:
            return ("ignored_extension", ext)
        if _is_transient_lock_name(entry_name):
            return ("transient_lock", entry_name)
        if self._is_sortifyignored_in_context(entry_name, ctx, is_dir=False):
            return ("sortifyignore", entry_name)
        if not check_package_suffix and self._is_actively_written_in_context(
            entry, ctx, sibling_index
        ):
            return ("active_write", entry_name)
        return None

    def _scan_target_exclusion(
        self, base: str, rel_path: str = "", *, prefer_first_segment: bool = False
    ) -> tuple[str, str] | None:
        scan_target = os.path.join(base, rel_path) if rel_path else base
        target_label = os.path.basename(scan_target.rstrip("/\\")) or scan_target
        has_rel = bool(rel_path)
        first_seg = (
            rel_path.replace("\\", "/").strip("/").split("/")[0] if has_rel else ""
        )
        sample = first_seg if (has_rel and prefer_first_segment) else target_label
        if has_rel and prefer_first_segment:
            if _is_quarantine_entry_name(first_seg, self.quarantine_prefixes):
                return ("quarantine", first_seg)
        elif self.is_quarantine(scan_target, base_dir=base):
            return ("quarantine", target_label)
        if has_rel:
            if (
                ext := self.matched_ignored_extension(scan_target, base_dir=base)
            ) is not None:
                return ("ignored_extension", ext)
            if self.is_transient_lock(scan_target, base_dir=base):
                return ("transient_lock", sample)
        if self.is_protected(scan_target, base_dir=base):
            return ("protected", sample)
        bundle_reason = self._bundle_exclusion_reason(scan_target, base_dir=base)
        if bundle_reason is not None:
            return (bundle_reason, sample)
        guarded_reason = self._guarded_subdir_reason(scan_target, base_dir=base)
        if guarded_reason is not None:
            return (guarded_reason, sample)
        if (
            has_rel
            and prefer_first_segment
            and self.is_quarantine(scan_target, base_dir=base)
        ):
            return ("quarantine", target_label)
        return None

    def can_descend_dir(
        self,
        dir_abs_path: str,
        dir_rel_path: str,
        current_depth: int,
        base_dir: str | None = None,
    ) -> bool:
        """Return True when scanner may descend into directory dir_rel_path at current_depth."""
        return (
            self._dir_descent_exclusion(
                dir_abs_path,
                dir_rel_path,
                current_depth=current_depth,
                base_dir=base_dir,
            )
            is None
        )

    def check_path(
        self,
        path_str: str,
        base_dir: str | None = None,
        check_depth: bool = False,
        check_hidden: bool = True,
    ) -> str | None:
        """Return exclusion reason ('protected', 'app_bundle', 'project_dir', 'ignored_dir', 'sortifyignore', 'quarantine', 'hidden', 'ignored_extension', 'transient_lock', 'max_depth') or None."""
        if not path_str:
            return "empty"
        return self._path_exclusion_reason(
            path_str,
            base_dir=base_dir,
            is_dir=None,
            include_quarantine=True,
            check_hidden=check_hidden,
            check_depth=check_depth,
        )


def discover_existing_folders(
    base_dir: str | None,
    dest_dir: str | None = None,
    settings: Any = None,
    include_hidden: bool = False,
) -> list[str]:
    """Discover existing user folders on disk in base_dir and optional dest_dir.

    Skips hidden folders, quarantine folders, macOS package bundles, sentinel
    project roots, IGNORED_DIRS, .sortifyignore matches, symlinks/junctions,
    and PROTECTED_PATHS so only legitimate user category directories are returned.
    """
    discovered_by_key: dict[str, str] = {}
    abs_base_norm = (
        _norm_boundary_path(str(base_dir))
        if base_dir and isinstance(base_dir, (str, os.PathLike))
        else None
    )
    # Order roots so dest_dir casing wins if both base_dir and dest_dir have same folder
    roots: list[str] = []
    for candidate in (base_dir, dest_dir):
        if candidate and isinstance(candidate, (str, os.PathLike)):
            abs_c = os.path.abspath(os.path.expanduser(str(candidate)))
            if os.path.isdir(abs_c) and abs_c not in roots:
                roots.append(abs_c)

    for root in roots:
        filt = ScanFilter.from_settings(
            settings=settings,
            base_dir=root,
            include_hidden=include_hidden,
            max_depth=1,
        )
        try:
            with os.scandir(root) as entries:
                for entry in sorted(entries, key=lambda e: e.name):
                    if not include_hidden and entry.name.startswith("."):
                        continue
                    if is_junction_entry(entry) or entry.is_symlink():
                        continue
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if (
                        abs_base_norm is not None
                        and _norm_boundary_path(entry.path) == abs_base_norm
                    ):
                        continue
                    if (
                        filt._dir_descent_exclusion(
                            entry.path,
                            entry.name,
                            base_dir=root,
                        )
                        is not None
                    ):
                        continue
                    norm_key = entry.name.lower()
                    discovered_by_key[norm_key] = entry.name
        except OSError as exc:
            logging.debug("Could not discover folders in %s: %s", root, exc)

    return sorted(discovered_by_key.values(), key=lambda s: (s.lower(), s))


def _count_quarantine_held_files(entry_path: str) -> int:
    """Count regular files held inside a skipped quarantine folder without following symlinks."""
    if not entry_path:
        return 0
    try:
        st = os.lstat(entry_path)
    except OSError:
        return 0
    if stat.S_ISLNK(st.st_mode):
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return 1 if stat.S_ISREG(st.st_mode) else 0

    count = 0
    stack = [entry_path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for child in entries:
                    if is_junction_entry(child) or child.is_symlink():
                        continue
                    try:
                        if child.is_dir(follow_symlinks=False):
                            stack.append(child.path)
                        elif child.is_file(follow_symlinks=False):
                            count += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return count


def _count_skipped_nested_files(
    entry_path: str,
    *,
    max_files: int = _MAX_DEPTH_PROBE_FILE_CAP,
    max_entries: int = _MAX_DEPTH_PROBE_ENTRY_CAP,
) -> tuple[int, bool, int]:
    """Count regular files inside a depth-skipped subfolder up to file and entry budgets without following symlinks."""
    if not entry_path or max_files < 0 or max_entries < 0:
        return 0, False, 0
    if max_entries == 0:
        return 0, True, 0
    try:
        st = os.lstat(entry_path)
    except OSError:
        return 0, False, 1
    if stat.S_ISLNK(st.st_mode):
        return 0, False, 0
    if not stat.S_ISDIR(st.st_mode):
        if stat.S_ISREG(st.st_mode):
            if max_files == 0:
                return 0, True, 1
            return 1, False, 1
        return 0, False, 1

    count = 0
    visited = 1
    stack = [entry_path]
    is_root = True
    while stack:
        current = stack.pop()
        if not is_root and visited >= max_entries:
            return count, True, visited
        is_root = False
        try:
            with os.scandir(current) as entries:
                for child in entries:
                    if visited >= max_entries:
                        return count, True, visited
                    visited += 1
                    if is_junction_entry(child) or child.is_symlink():
                        continue
                    try:
                        if child.is_dir(follow_symlinks=False):
                            stack.append(child.path)
                        elif child.is_file(follow_symlinks=False):
                            if count >= max_files:
                                return count, True, visited
                            count += 1
                    except OSError:
                        continue
        except OSError:
            continue
    return count, False, visited


def _scan_dir_recursive(
    base: str,
    rel_path: str,
    scan_filter: ScanFilter,
    current_depth: int = 0,
    *,
    _target_checked: bool = False,
    _prefer_first_segment: bool = False,
    _dir_ctx: _ScanDirContext | None = None,
) -> list[str]:
    """Walk a directory deterministically while enforcing ScanFilter rules and depth limits."""
    files: list[str] = []
    try:
        scan_target = os.path.join(base, rel_path) if rel_path else base
        if not _target_checked:
            target_exclusion = scan_filter._scan_target_exclusion(
                base,
                rel_path,
                prefer_first_segment=_prefer_first_segment,
            )
            if target_exclusion is not None:
                scan_filter.diagnostics.record(*target_exclusion)
                if target_exclusion[0] == "quarantine":
                    scan_filter.diagnostics.record_quarantine_files(
                        _count_quarantine_held_files(scan_target)
                    )
                return files

        dir_ctx = (
            _dir_ctx
            if _dir_ctx is not None
            else scan_filter._build_scan_dir_context(base, rel_path)
        )

        with os.scandir(dir_ctx.dir_abs) as entries:
            sorted_entries = sorted(entries, key=lambda e: e.name)
            sibling_index = scan_filter._seed_dir_siblings(
                dir_ctx.dir_abs,
                (entry.name for entry in sorted_entries),
                norm_key=dir_ctx.dir_norm,
            )
            for entry in sorted_entries:
                entry_name = entry.name
                if (
                    entry_name in _INTERNAL_OWNED_DIRS
                    or entry_name == SORTIFYIGNORE_FILENAME
                ):
                    continue
                if not scan_filter.include_hidden and entry_name.startswith("."):
                    scan_filter.diagnostics.record("hidden", entry_name)
                    continue
                if _is_quarantine_entry_name(
                    entry_name, scan_filter.quarantine_prefixes
                ):
                    scan_filter.diagnostics.record("quarantine", entry_name)
                    scan_filter.diagnostics.record_quarantine_files(
                        _count_quarantine_held_files(entry.path)
                    )
                    continue
                entry_rel_path = (
                    os.path.join(rel_path, entry_name) if rel_path else entry_name
                )
                entry_abs_path = entry.path

                is_link = (
                    is_junction_entry(entry)
                    or entry.is_symlink()
                    or entry_name.lower().endswith(".lnk")
                )
                if not is_link and entry.is_dir(follow_symlinks=False):
                    dir_exclusion = scan_filter._dir_descent_exclusion_in_context(
                        entry_abs_path,
                        entry_name,
                        dir_ctx,
                        current_depth=current_depth,
                    )
                    if dir_exclusion is not None:
                        scan_filter.diagnostics.record(*dir_exclusion)
                        if (
                            dir_exclusion[0] == "max_depth"
                            and not scan_filter.diagnostics._max_depth_files_capped
                        ):
                            remaining_files = max(
                                0,
                                _MAX_DEPTH_PROBE_FILE_CAP
                                - scan_filter.diagnostics._max_depth_files,
                            )
                            remaining_entries = max(
                                0,
                                _MAX_DEPTH_PROBE_ENTRY_CAP
                                - scan_filter.diagnostics._max_depth_probe_entries,
                            )
                            nested_count, capped, entries_visited = (
                                _count_skipped_nested_files(
                                    entry_abs_path,
                                    max_files=remaining_files,
                                    max_entries=remaining_entries,
                                )
                            )
                            scan_filter.diagnostics._record_max_depth_files(
                                nested_count,
                                capped=capped,
                                entries_visited=entries_visited,
                            )
                        continue
                    child_ctx = scan_filter._descend_scan_dir_context(
                        dir_ctx,
                        entry_name,
                        entry_abs_path,
                    )
                    files.extend(
                        _scan_dir_recursive(
                            base,
                            entry_rel_path,
                            scan_filter=scan_filter,
                            current_depth=current_depth + 1,
                            _target_checked=True,
                            _dir_ctx=child_ctx,
                        )
                    )
                else:
                    file_exclusion = scan_filter._file_entry_exclusion_in_context(
                        entry,
                        dir_ctx,
                        sibling_index,
                        check_package_suffix=is_link,
                    )
                    if file_exclusion is not None:
                        scan_filter.diagnostics.record(*file_exclusion)
                        continue
                    if is_link:
                        LinkManager.register_link(base, entry_rel_path)
                    files.append(entry_rel_path)
    except Exception as e:
        logging.error(
            f"Failed to scan directory {os.path.join(base, rel_path)}: {e}",
            exc_info=True,
        )
    return files


def get_files_recursively(
    base: str,
    rel_path: str = "",
    include_hidden: bool = False,
    max_depth: int | None = None,
    settings: Any = None,
    scan_filter: ScanFilter | None = None,
) -> list:
    """List files in a directory deterministically while honoring ScanFilter and max_depth."""
    if rel_path == "":
        LinkManager.clear()

    ctx_filter = (
        _ACTIVE_SCAN_FILTER.get()
        if scan_filter is None
        and settings is None
        and max_depth is None
        and not include_hidden
        else None
    )
    active_filter = (
        scan_filter
        or ctx_filter
        or ScanFilter.from_settings(
            settings=settings,
            base_dir=base,
            include_hidden=include_hidden,
            max_depth=max_depth,
        )
    )
    if rel_path == "":
        active_filter.diagnostics.reset(effective_max_depth=active_filter.max_depth)
        active_filter.refresh_active_write_snapshots()

    start_depth = (
        len([s for s in rel_path.replace("\\", "/").strip("/").split("/") if s])
        if rel_path
        else 0
    )
    files = _scan_dir_recursive(
        base,
        rel_path,
        scan_filter=active_filter,
        current_depth=start_depth,
        _prefer_first_segment=bool(rel_path),
    )
    if rel_path == "":
        _LAST_SCAN_DIAGNOSTICS.set(active_filter.diagnostics.to_dict())
        return sorted(files)
    return files


def parse_item_identifier(item: str, default_base_dir: str = "") -> tuple[str, str]:
    """Parse an item identifier into (source_root, relative_path)."""
    if "::" in item:
        src_root, rel_path = item.split("::", 1)
        return os.path.normpath(src_root), rel_path
    base = os.path.normpath(default_base_dir) if default_base_dir else ""
    return base, item


def get_files_from_sources(
    source_dirs: list[str],
    include_hidden: bool = False,
    max_depth: int | None = None,
    settings: Any = None,
    scan_filter: ScanFilter | None = None,
) -> list[str]:
    """Scan all configured source roots and produce namespaced relative path identifiers."""
    norm_sources = []
    for d in source_dirs:
        if d:
            abs_d = os.path.normpath(os.path.abspath(os.path.expanduser(d)))
            if abs_d not in norm_sources and os.path.isdir(abs_d):
                norm_sources.append(abs_d)

    if not norm_sources:
        empty_diag = ScanDiagnostics(effective_max_depth=max_depth)
        _LAST_SCAN_DIAGNOSTICS.set(empty_diag.to_dict())
        return []

    if len(norm_sources) == 1:
        return get_files_recursively(
            norm_sources[0],
            include_hidden=include_hidden,
            max_depth=max_depth,
            settings=settings,
            scan_filter=scan_filter,
        )

    all_files = []
    combined_diag = ScanDiagnostics(
        effective_max_depth=(
            scan_filter.max_depth if scan_filter is not None else max_depth
        )
    )
    for src_root in norm_sources:
        root_filter = scan_filter or ScanFilter.from_settings(
            settings=settings,
            base_dir=src_root,
            include_hidden=include_hidden,
            max_depth=max_depth,
        )
        scanned = get_files_recursively(
            src_root,
            include_hidden=include_hidden,
            max_depth=max_depth,
            settings=settings,
            scan_filter=root_filter,
        )
        combined_diag.merge(root_filter.diagnostics)
        for rel_path in scanned:
            all_files.append(f"{src_root}::{rel_path}")

    if scan_filter is not None:
        scan_filter.diagnostics = combined_diag
    _LAST_SCAN_DIAGNOSTICS.set(combined_diag.to_dict())
    return sorted(all_files)
