"""Fail when ty reports errors, new warnings, forbidden suppressions, or stale ceilings.

Runs ``ty check`` concurrently across ``linux``, ``darwin``, and ``win32`` by
default and validates all configured source roots (``app``, ``scripts``,
``tests``, ``.agents``, ``sandbox_cli.py``) or a scoped list of staged files:

- Any unbaselined error-level diagnostic on any platform fails immediately.
- Warning ceilings and baseline entries are forbidden outside ``tests/``
  (including ``smart_autosorter/``, ``scripts/``, ``.agents/``, and ``sandbox_cli.py``).
- ``tests/ty_baseline.json`` enforces per-``(file, rule)`` upper-bound ceilings
  across platforms without column-span fragility, while
  ``[tool.sortify.ty-warning-ceilings]`` enforces per-file warning ceilings.
- Across multi-platform runs, any stale ceiling whose highest diagnostic count
  across ``linux``, ``darwin``, and ``win32`` drops below its configured limit
  fails immediately (across the full repository or per checked file in scoped
  runs, while single-OS ``--platform`` runs skip stale-ceiling ratchets);
  ``--sync-baseline`` updates ``tests/ty_baseline.json`` deterministically from
  any OS.
- Scoped runs expand changed Python modules to transitive AST reverse-dependent
  callers (including deferred function-local imports) and escalate to a
  full-repository check when touching ``tests/conftest.py``,
  ``smart_autosorter/ui/protocols.py``, configuration triggers, or over half of tracked
  Python files. ``--from-pre-commit`` also inspects staged deletions and skips
  non-Python commits.

Usage:
  uv run python scripts/check_ty_warnings.py [ty_report.json | PATH ...]
      [--platform PLATFORM] [--from-pre-commit] [--github-annotations]
      [--sync-baseline]
"""

import argparse
import ast
import json
import os
import shutil
import subprocess
import sys
import tomllib
from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
PLATFORMS: tuple[str, ...] = ("linux", "darwin", "win32")
WARNING_SEVERITIES = frozenset({"minor", "info"})
FORBIDDEN_PREFIXES: tuple[str, ...] = ("smart_autosorter/", "scripts/", ".agents/")
FORBIDDEN_ROOTS = frozenset(
    {"smart_autosorter", "scripts", ".agents", "sandbox_cli.py"}
)
DEFAULT_CHECK_PATHS: tuple[str, ...] = (
    "smart_autosorter",
    "scripts",
    "tests",
    ".agents",
    "sandbox_cli.py",
)
TY_INCLUDE_OVERRIDE = 'src.include = ["smart_autosorter", "scripts", "tests", ".agents", "sandbox_cli.py"]'
DEFAULT_BASELINE_REL_PATH = Path("tests/ty_baseline.json")
CONFIG_TRIGGER_PATHS = frozenset(
    {
        "pyproject.toml",
        "uv.lock",
        "tests/ty_baseline.json",
        "ty.toml",
    }
)
FULL_REPO_TRIGGER_PATHS = frozenset(
    {
        "tests/conftest.py",
        "smart_autosorter/ui/protocols.py",
    }
)
_SKIPPED_WALK_DIRS = frozenset({"__pycache__", ".git", ".venv", ".pytest_cache"})


def load_ceilings(pyproject: Path) -> dict[str, int]:
    """Load per-file ty warning ceilings from pyproject.toml."""
    with open(pyproject, "rb") as fh:
        config = tomllib.load(fh)
    raw = config.get("tool", {}).get("sortify", {}).get("ty-warning-ceilings", {})
    return {path.replace("\\", "/"): int(limit) for path, limit in raw.items()}


def _configured_baseline_path(pyproject: Path) -> Path | None:
    """Return explicitly configured [tool.ty].baseline path if present in pyproject.toml."""
    with open(pyproject, "rb") as fh:
        config = tomllib.load(fh)
    raw_baseline = config.get("tool", {}).get("ty", {}).get("baseline")
    if not isinstance(raw_baseline, str) or not raw_baseline.strip():
        return None
    candidate = Path(raw_baseline)
    if not candidate.is_absolute():
        candidate = pyproject.resolve().parent / candidate
    return candidate


def load_baseline_path(pyproject: Path, repo_root: Path | None = None) -> Path | None:
    """Return the active ty baseline JSON path (explicit config or default tests/ty_baseline.json)."""
    configured = _configured_baseline_path(pyproject)
    if configured is not None:
        return configured
    root = (repo_root or pyproject.resolve().parent).resolve()
    default_candidate = root / DEFAULT_BASELINE_REL_PATH
    if default_candidate.exists():
        return default_candidate
    return None


def _normalize_path(raw_path: str, repo_root: Path) -> str:
    norm = raw_path.replace("\\", "/")
    root_prefix = repo_root.resolve().as_posix().rstrip("/") + "/"
    if norm.startswith(root_prefix):
        norm = norm[len(root_prefix) :]
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_forbidden_source_path(norm_path: str) -> bool:
    return norm_path in FORBIDDEN_ROOTS or norm_path.startswith(FORBIDDEN_PREFIXES)


def _is_forbidden_baseline_path(norm_path: str) -> bool:
    return _is_forbidden_source_path(norm_path) or not norm_path.startswith("tests/")


def check_baseline(pyproject: Path, repo_root: Path | None = None) -> list[str]:
    """Validate baseline JSON structure and ensure entries stay restricted to tests/."""
    root = (repo_root or pyproject.resolve().parent).resolve()
    configured = _configured_baseline_path(pyproject)
    baseline_path = configured or load_baseline_path(pyproject, repo_root=root)
    if baseline_path is None:
        return []
    rel_baseline = _normalize_path(str(baseline_path), root)
    if not baseline_path.is_file():
        return [f"{rel_baseline}: configured ty baseline file does not exist"]
    try:
        with open(baseline_path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        return [f"{rel_baseline}: failed to parse ty baseline JSON ({exc})"]
    if not isinstance(payload, dict):
        return [f"{rel_baseline}: ty baseline must be a JSON object"]

    files_obj = payload.get("files", payload)
    if not isinstance(files_obj, dict):
        return [f"{rel_baseline}: ty baseline 'files' must be a JSON object"]

    failures: list[str] = []
    for raw_file in sorted(files_obj):
        if raw_file == "version" and files_obj is payload:
            continue
        norm_file = _normalize_path(str(raw_file), root)
        if _is_forbidden_baseline_path(norm_file):
            failures.append(
                f"{norm_file}: baseline entries are forbidden for smart_autosorter/, scripts/, "
                f".agents/, and sandbox_cli.py (found in {rel_baseline})"
            )
            continue

        raw_rules = files_obj[raw_file]
        if isinstance(raw_rules, dict):
            if not raw_rules:
                failures.append(
                    f"{norm_file}: empty rule ceiling map in {rel_baseline}; "
                    "remove clean files from baseline"
                )
                continue
            for rule_name, limit in sorted(raw_rules.items()):
                if (
                    not isinstance(rule_name, str)
                    or not rule_name.strip()
                    or isinstance(limit, bool)
                    or not isinstance(limit, int)
                    or limit <= 0
                ):
                    failures.append(
                        f"{norm_file} [{rule_name}]: invalid baseline ceiling "
                        f"{limit!r} in {rel_baseline} (expected positive integer)"
                    )
        elif isinstance(raw_rules, list):
            if raw_rules:
                failures.append(
                    f"{norm_file}: column-locked list baseline entries are not "
                    f"supported in {rel_baseline}; run --sync-baseline to write "
                    "(file, rule) ceilings"
                )
        else:
            failures.append(
                f"{norm_file}: baseline entry in {rel_baseline} must map rule names "
                "to positive integer ceilings"
            )
    return failures


def load_baseline_ceilings(
    pyproject: Path, repo_root: Path | None = None
) -> dict[str, dict[str, int]]:
    """Load (file, rule) integer ceilings from tests/ty_baseline.json when present."""
    root = (repo_root or pyproject.resolve().parent).resolve()
    baseline_path = load_baseline_path(pyproject, repo_root=root)
    if baseline_path is None or not baseline_path.is_file():
        return {}
    try:
        with open(baseline_path, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    files_obj = payload.get("files", payload)
    if not isinstance(files_obj, dict):
        return {}

    result: dict[str, dict[str, int]] = {}
    for raw_file, raw_rules in files_obj.items():
        if raw_file == "version" and files_obj is payload:
            continue
        if not isinstance(raw_rules, Mapping):
            continue
        norm_file = _normalize_path(str(raw_file), root)
        parsed_rules: dict[str, int] = {}
        for rule_name, limit in raw_rules.items():
            if (
                isinstance(rule_name, str)
                and rule_name.strip()
                and not isinstance(limit, bool)
                and isinstance(limit, int)
            ):
                parsed_rules[rule_name] = limit
        if parsed_rules:
            result[norm_file] = parsed_rules
    return result


def _format_diagnostic(item: dict[str, Any], norm_path: str) -> str:
    loc = item.get("location", {})
    begin = (loc.get("positions") or {}).get("begin") or {}
    line = begin.get("line", 1)
    col = begin.get("column", 1)
    rule = item.get("check_name", "ty")
    desc = item.get("description", rule)
    return f"{norm_path}:{line}:{col}: {desc}"


def check(
    report: list[dict[str, Any]] | Mapping[str, list[dict[str, Any]]],
    ceilings: dict[str, int],
    repo_root: Path | None = None,
    *,
    baseline_ceilings: Mapping[str, Mapping[str, int]] | None = None,
    enforce_ratchet: bool = True,
    ratchet_paths: Iterable[str] | None = None,
) -> list[str]:
    """Return failure messages for errors, forbidden entries, ceiling breaches, or stale ceilings."""
    root = (repo_root or REPO_ROOT).resolve()
    normalized_ratchet_paths: set[str] | None = (
        {_normalize_path(path, root) for path in ratchet_paths}
        if ratchet_paths is not None
        else None
    )
    normalized_ceilings = {
        _normalize_path(path, root): limit for path, limit in ceilings.items()
    }
    normalized_baseline: dict[str, dict[str, int]] = {}
    if baseline_ceilings:
        for path, rules_map in baseline_ceilings.items():
            norm_path = _normalize_path(path, root)
            normalized_baseline[norm_path] = {
                str(rule): int(limit) for rule, limit in rules_map.items()
            }

    if isinstance(report, Mapping):
        platform_reports: dict[str, list[dict[str, Any]]] = {
            str(plat): list(items) for plat, items in report.items()
        }
        multi_platform = True
    else:
        platform_reports = {"default": list(report)}
        multi_platform = False

    failures: list[str] = []
    forbidden_ceiling_modules: set[str] = set()
    for module in sorted(normalized_ceilings):
        if _is_forbidden_source_path(module):
            forbidden_ceiling_modules.add(module)
            failures.append(
                f"{module}: warning ceilings are forbidden for smart_autosorter/, scripts/, "
                ".agents/, and sandbox_cli.py in [tool.sortify.ty-warning-ceilings]"
            )

    forbidden_baseline_modules: set[str] = set()
    for module in sorted(normalized_baseline):
        if _is_forbidden_baseline_path(module):
            forbidden_baseline_modules.add(module)
            failures.append(
                f"{module}: baseline entries are forbidden for smart_autosorter/, scripts/, "
                ".agents/, and sandbox_cli.py (found in tests/ty_baseline.json)"
            )

    counts_by_platform: dict[str, Counter[str]] = {}
    warnings_by_platform: dict[str, defaultdict[str, list[str]]] = {}
    rule_counts_by_platform: dict[str, Counter[tuple[str, str]]] = {}
    rule_diags_by_platform: dict[str, defaultdict[tuple[str, str], list[str]]] = {}
    errors_seen: dict[str, list[str]] = defaultdict(list)

    for plat_name, items in platform_reports.items():
        plat_counts: Counter[str] = Counter()
        plat_warnings: defaultdict[str, list[str]] = defaultdict(list)
        plat_rule_counts: Counter[tuple[str, str]] = Counter()
        plat_rule_diags: defaultdict[tuple[str, str], list[str]] = defaultdict(list)

        for item in items:
            loc = item.get("location") or {}
            raw_path = str(loc.get("path", "<unknown>"))
            norm_path = _normalize_path(raw_path, root)
            rule = str(item.get("check_name", "ty"))
            severity = str(item.get("severity", "major")).lower()
            formatted = _format_diagnostic(item, norm_path)

            file_rule_map = (
                {}
                if norm_path in forbidden_baseline_modules
                or _is_forbidden_baseline_path(norm_path)
                else normalized_baseline.get(norm_path, {})
            )
            if rule in file_rule_map and file_rule_map[rule] > 0:
                plat_rule_counts[(norm_path, rule)] += 1
                plat_rule_diags[(norm_path, rule)].append(formatted)
            elif severity in WARNING_SEVERITIES:
                plat_counts[norm_path] += 1
                plat_warnings[norm_path].append(formatted)
            else:
                if plat_name not in errors_seen[formatted]:
                    errors_seen[formatted].append(plat_name)

        counts_by_platform[plat_name] = plat_counts
        warnings_by_platform[plat_name] = plat_warnings
        rule_counts_by_platform[plat_name] = plat_rule_counts
        rule_diags_by_platform[plat_name] = plat_rule_diags

    for formatted_err, err_plats in errors_seen.items():
        if multi_platform:
            plat_suffix = f" [{', '.join(err_plats)}]"
        else:
            plat_suffix = ""
        failures.append(f"error: {formatted_err}{plat_suffix}")

    all_baselined_pairs = sorted(
        {pair for rc in rule_counts_by_platform.values() for pair in rc}
    )
    for module, rule in all_baselined_pairs:
        rule_ceiling = normalized_baseline.get(module, {}).get(rule, 0)
        exceeding_plats = [
            plat
            for plat, rc in rule_counts_by_platform.items()
            if rc.get((module, rule), 0) > rule_ceiling
        ]
        if not exceeding_plats:
            continue
        worst_plat = max(
            exceeding_plats,
            key=lambda p: rule_counts_by_platform[p].get((module, rule), 0),
        )
        worst_count = rule_counts_by_platform[worst_plat][(module, rule)]
        details = "; ".join(rule_diags_by_platform[worst_plat][(module, rule)][:5])
        plat_note = f" on {', '.join(exceeding_plats)}" if multi_platform else ""
        failures.append(
            f"{module} [{rule}]: {worst_count} diagnostic(s){plat_note} exceeds its "
            f"baseline ceiling of {rule_ceiling} ({details})"
        )

    all_warned_modules = sorted(
        {mod for counts in counts_by_platform.values() for mod in counts}
    )
    for module in all_warned_modules:
        if module in forbidden_ceiling_modules:
            ceiling = 0
        else:
            ceiling = normalized_ceilings.get(module, 0)

        exceeding_plats = [
            plat
            for plat, counts in counts_by_platform.items()
            if counts.get(module, 0) > ceiling
        ]
        if not exceeding_plats:
            continue

        worst_plat = max(
            exceeding_plats, key=lambda p: counts_by_platform[p].get(module, 0)
        )
        worst_count = counts_by_platform[worst_plat][module]
        details = "; ".join(warnings_by_platform[worst_plat][module][:5])
        plat_note = f" on {', '.join(exceeding_plats)}" if multi_platform else ""

        if module not in normalized_ceilings or module in forbidden_ceiling_modules:
            failures.append(
                f"{module}: {worst_count} warning(s){plat_note} exceeds its ceiling "
                f"of 0 (unlisted files must remain warning-free: {details})"
            )
        else:
            failures.append(
                f"{module}: {worst_count} warning(s){plat_note} exceeds its ceiling "
                f"of {ceiling} ({details})"
            )

    for module, ceiling in sorted(normalized_ceilings.items()):
        if module in forbidden_ceiling_modules:
            continue
        if ceiling <= 0:
            failures.append(
                f"{module}: invalid ceiling {ceiling}; remove clean files from "
                "[tool.sortify.ty-warning-ceilings]"
            )
            continue
        if repo_root is not None and not (root / module).is_file():
            failures.append(
                f"{module}: file does not exist (remove stale ceiling of {ceiling} "
                "from [tool.sortify.ty-warning-ceilings])"
            )
            continue
        if not enforce_ratchet or not platform_reports:
            continue
        if (
            normalized_ratchet_paths is not None
            and module not in normalized_ratchet_paths
        ):
            continue

        max_count = max(
            (counts.get(module, 0) for counts in counts_by_platform.values()),
            default=0,
        )
        if max_count == 0:
            failures.append(
                f"{module}: 0 warnings is below its ceiling of {ceiling}; "
                "remove it from [tool.sortify.ty-warning-ceilings]"
            )
        elif max_count < ceiling:
            failures.append(
                f"{module}: {max_count} warning(s) is below its ceiling of {ceiling}; "
                f"lower it to {max_count} in [tool.sortify.ty-warning-ceilings]"
            )

    for module, rules_map in sorted(normalized_baseline.items()):
        if module in forbidden_baseline_modules:
            continue
        if repo_root is not None and not (root / module).is_file():
            failures.append(
                f"{module}: file does not exist (remove stale baseline entry "
                "from tests/ty_baseline.json)"
            )
            continue
        ratchet_module = (
            enforce_ratchet
            and bool(platform_reports)
            and (normalized_ratchet_paths is None or module in normalized_ratchet_paths)
        )
        for rule, rule_ceiling in sorted(rules_map.items()):
            if rule_ceiling <= 0:
                failures.append(
                    f"{module} [{rule}]: invalid baseline ceiling {rule_ceiling}; "
                    "remove clean rules from tests/ty_baseline.json"
                )
                continue
            if not ratchet_module:
                continue

            max_rule_count = max(
                (rc.get((module, rule), 0) for rc in rule_counts_by_platform.values()),
                default=0,
            )
            if max_rule_count == 0:
                failures.append(
                    f"{module} [{rule}]: 0 diagnostics is below its baseline "
                    f"ceiling of {rule_ceiling}; run "
                    "'uv run python scripts/check_ty_warnings.py --sync-baseline' "
                    "to remove it from tests/ty_baseline.json"
                )
            elif max_rule_count < rule_ceiling:
                failures.append(
                    f"{module} [{rule}]: {max_rule_count} diagnostic(s) is below "
                    f"its baseline ceiling of {rule_ceiling}; run "
                    "'uv run python scripts/check_ty_warnings.py --sync-baseline' "
                    f"to lower it to {max_rule_count} in tests/ty_baseline.json"
                )

    return failures


def _ty_command(
    platform: str | None = None,
    paths: Sequence[str] | None = None,
) -> list[str]:
    venv_ty = Path(sys.executable).resolve().parent / (
        "ty.exe" if sys.platform == "win32" else "ty"
    )
    if venv_ty.is_file():
        cmd = [
            str(venv_ty),
            "check",
            "-c",
            TY_INCLUDE_OVERRIDE,
            "--output-format",
            "gitlab",
        ]
    else:
        which_ty = shutil.which("ty")
        if which_ty:
            cmd = [
                which_ty,
                "check",
                "-c",
                TY_INCLUDE_OVERRIDE,
                "--output-format",
                "gitlab",
            ]
        else:
            cmd = [
                sys.executable,
                "-m",
                "ty",
                "check",
                "-c",
                TY_INCLUDE_OVERRIDE,
                "--output-format",
                "gitlab",
            ]
    if platform:
        cmd.extend(["--platform", platform])
    if paths:
        cmd.extend(paths)
    return cmd


def run_ty_report(
    repo_root: Path,
    *,
    platform: str | None = None,
    paths: Sequence[str] | None = None,
) -> tuple[int, list[dict[str, Any]] | None, str]:
    """Execute ty check in GitLab JSON format and parse the diagnostic list."""
    target_paths: Sequence[str] = (
        tuple(paths)
        if paths is not None
        else tuple(p for p in DEFAULT_CHECK_PATHS if (repo_root / p).exists())
    )
    if not target_paths:
        return 0, [], ""
    res = subprocess.run(
        _ty_command(platform=platform, paths=target_paths),
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    stdout = res.stdout.strip()
    if not stdout:
        if res.returncode != 0:
            return (
                res.returncode,
                None,
                res.stderr.strip() or f"ty check exited with code {res.returncode}",
            )
        return 0, [], ""
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError as exc:
        err_detail = res.stderr.strip() or str(exc)
        return (
            res.returncode or 1,
            None,
            f"Failed to parse ty JSON output: {err_detail}",
        )
    if not isinstance(parsed, list):
        return (
            res.returncode or 1,
            None,
            "Unexpected ty JSON payload (expected a list of diagnostics).",
        )
    return res.returncode, parsed, res.stderr.strip()


def run_ty_reports_parallel(
    repo_root: Path,
    platforms: Sequence[str] = PLATFORMS,
    *,
    paths: Sequence[str] | None = None,
) -> dict[str, tuple[int, list[dict[str, Any]] | None, str]]:
    """Execute ty check concurrently across all target platforms."""
    target_platforms = tuple(platforms)
    if not target_platforms:
        return {}
    with ThreadPoolExecutor(max_workers=len(target_platforms)) as pool:
        if paths is None:
            futures = {
                plat: pool.submit(run_ty_report, repo_root, platform=plat)
                for plat in target_platforms
            }
        else:
            futures = {
                plat: pool.submit(run_ty_report, repo_root, platform=plat, paths=paths)
                for plat in target_platforms
            }
        return {plat: futures[plat].result() for plat in target_platforms}


def sync_baseline(
    platform_reports: Mapping[str, Sequence[dict[str, Any]]],
    pyproject: Path,
    repo_root: Path,
) -> tuple[Path, dict[str, dict[str, int]], list[str]]:
    """Compute max (file, rule) ceilings across platforms and write tests/ty_baseline.json."""
    root = repo_root.resolve()
    target_path = _configured_baseline_path(pyproject) or (
        root / DEFAULT_BASELINE_REL_PATH
    )

    forbidden_failures: list[str] = []
    seen_forbidden: set[str] = set()
    counts_by_plat: dict[str, Counter[tuple[str, str]]] = {}

    for plat_name, items in platform_reports.items():
        plat_counter: Counter[tuple[str, str]] = Counter()
        for item in items:
            loc = item.get("location") or {}
            raw_path = str(loc.get("path", "<unknown>"))
            norm_path = _normalize_path(raw_path, root)
            rule = str(item.get("check_name", "ty"))
            if _is_forbidden_baseline_path(norm_path):
                formatted = _format_diagnostic(item, norm_path)
                msg = (
                    f"error: {formatted} [{plat_name}] "
                    "(cannot baseline diagnostics outside tests/)"
                )
                if msg not in seen_forbidden:
                    seen_forbidden.add(msg)
                    forbidden_failures.append(msg)
                continue
            if (root / norm_path).is_file():
                plat_counter[(norm_path, rule)] += 1
        counts_by_plat[plat_name] = plat_counter

    if forbidden_failures:
        return target_path, {}, forbidden_failures

    all_pairs = sorted(
        {pair for counter in counts_by_plat.values() for pair in counter}
    )
    files_map: dict[str, dict[str, int]] = {}
    for norm_path, rule in all_pairs:
        max_count = max(
            (counter.get((norm_path, rule), 0) for counter in counts_by_plat.values()),
            default=0,
        )
        if max_count > 0:
            files_map.setdefault(norm_path, {})[rule] = max_count

    ordered_files = {
        file_key: dict(sorted(rules_map.items()))
        for file_key, rules_map in sorted(files_map.items())
    }
    payload = {
        "version": 1,
        "files": ordered_files,
    }
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with open(target_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(payload, indent=2) + "\n")
    return target_path, ordered_files, []


def _emit_github_annotations(failures: list[str]) -> None:
    for failure in failures:
        target_file = "pyproject.toml"
        if not failure.startswith("error: "):
            candidate = failure.split(":", 1)[0].split(" [", 1)[0]
            if (
                "below its ceiling" not in failure
                and "below its baseline ceiling" not in failure
                and "does not exist" not in failure
                and "warning ceilings are forbidden" not in failure
                and "baseline entries are forbidden" not in failure
                and "invalid baseline ceiling" not in failure
                and "empty rule ceiling map" not in failure
                and "column-locked list baseline" not in failure
            ):
                target_file = candidate
            elif "tests/ty_baseline.json" in failure:
                target_file = "tests/ty_baseline.json"
        else:
            rest = failure[len("error: ") :]
            target_file = rest.split(":", 1)[0]
        clean_msg = failure.replace("\r", " ").replace("\n", " ")
        print(f"::error file={target_file},title=ty warning ceiling::{clean_msg}")


def _discover_check_python_files(root: Path) -> list[str]:
    """Return sorted repo-relative Python files across DEFAULT_CHECK_PATHS."""
    discovered: set[str] = set()
    for rel_entry in DEFAULT_CHECK_PATHS:
        entry_path = root / rel_entry
        if entry_path.is_file() and rel_entry.endswith((".py", ".pyi")):
            discovered.add(_normalize_path(rel_entry, root))
        elif entry_path.is_dir():
            for dirpath, dirnames, filenames in os.walk(entry_path):
                dirnames[:] = [
                    d for d in sorted(dirnames) if d not in _SKIPPED_WALK_DIRS
                ]
                for fname in sorted(filenames):
                    if fname.endswith((".py", ".pyi")):
                        full_path = Path(dirpath) / fname
                        discovered.add(_normalize_path(str(full_path), root))
    return sorted(discovered)


def _module_name_for_path(norm_path: str) -> str | None:
    """Convert a repo-relative Python file path into its dotted importable module name."""
    pure = Path(norm_path)
    if pure.suffix not in (".py", ".pyi"):
        return None
    parts = list(pure.with_suffix("").parts)
    if not parts:
        return None
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return None
    return ".".join(parts)


def build_reverse_import_graph(
    root: Path,
    *,
    extra_paths: Iterable[str] = (),
) -> tuple[dict[str, set[str]], list[str]]:
    """Build an AST reverse-import graph across DEFAULT_CHECK_PATHS.

    Walks all AST nodes (including function-local deferred imports and
    ``if TYPE_CHECKING:`` blocks) and maps each imported module path to the
    set of repo-relative files that import it.
    """
    py_files = _discover_check_python_files(root)
    module_to_paths: defaultdict[str, set[str]] = defaultdict(set)
    for rel_path in py_files:
        mod_name = _module_name_for_path(rel_path)
        if mod_name:
            module_to_paths[mod_name].add(rel_path)
    for extra in extra_paths:
        norm_extra = _normalize_path(extra, root)
        mod_name = _module_name_for_path(norm_extra)
        if mod_name:
            module_to_paths[mod_name].add(norm_extra)

    reverse_deps: defaultdict[str, set[str]] = defaultdict(set)
    for caller_rel in py_files:
        caller_file = root / caller_rel
        try:
            source = caller_file.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=caller_rel)
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
            continue

        pkg_parts = list(Path(caller_rel).parent.parts)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name
                    if name in module_to_paths:
                        for target_rel in module_to_paths[name]:
                            if target_rel != caller_rel:
                                reverse_deps[target_rel].add(caller_rel)
                    else:
                        parent = name.rpartition(".")[0]
                        while parent:
                            if parent in module_to_paths:
                                for target_rel in module_to_paths[parent]:
                                    if target_rel != caller_rel:
                                        reverse_deps[target_rel].add(caller_rel)
                                break
                            parent = parent.rpartition(".")[0]
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    up = node.level - 1
                    if up > len(pkg_parts):
                        continue
                    prefix = pkg_parts[: len(pkg_parts) - up]
                    base = (
                        ".".join([*prefix, node.module])
                        if node.module
                        else ".".join(prefix)
                    )
                else:
                    base = node.module or ""

                if base in module_to_paths:
                    for target_rel in module_to_paths[base]:
                        if target_rel != caller_rel:
                            reverse_deps[target_rel].add(caller_rel)
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub_mod = f"{base}.{alias.name}" if base else alias.name
                    if sub_mod in module_to_paths:
                        for target_rel in module_to_paths[sub_mod]:
                            if target_rel != caller_rel:
                                reverse_deps[target_rel].add(caller_rel)

    return dict(reverse_deps), py_files


def expand_reverse_dependents(
    seed_paths: Sequence[str],
    reverse_deps: Mapping[str, Iterable[str]],
) -> list[str]:
    """Return seed_paths plus all transitive reverse-dependent callers in deterministic order."""
    ordered_seeds: list[str] = []
    seen: set[str] = set()
    for path in seed_paths:
        if path not in seen:
            seen.add(path)
            ordered_seeds.append(path)

    queue: deque[str] = deque(ordered_seeds)
    discovered_dependents: set[str] = set()
    while queue:
        current = queue.popleft()
        for caller in sorted(reverse_deps.get(current, ())):
            if caller not in seen:
                seen.add(caller)
                discovered_dependents.add(caller)
                queue.append(caller)

    return ordered_seeds + sorted(discovered_dependents)


def _staged_deleted_paths(repo_root: Path) -> list[str]:
    """Return normalized repo-relative paths staged for deletion in Git."""
    if not (repo_root / ".git").exists():
        return []
    try:
        res = subprocess.run(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "diff",
                "--staged",
                "--no-renames",
                "--name-only",
                "--diff-filter=D",
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []
    if res.returncode != 0:
        return []
    return [
        _normalize_path(line.strip(), repo_root)
        for line in res.stdout.splitlines()
        if line.strip()
    ]


def _count_tracked_python_files(repo_root: Path) -> int:
    """Return the count of Git-tracked Python files (.py/.pyi) in repo_root."""
    if not (repo_root / ".git").exists():
        return 0
    try:
        res = subprocess.run(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "ls-files",
                "--",
                "*.py",
                "*.pyi",
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return 0
    if res.returncode != 0:
        return 0
    return sum(1 for line in res.stdout.splitlines() if line.strip())


def _is_relevant_deleted_path(norm_path: str, trigger_paths: set[str]) -> bool:
    if norm_path in trigger_paths or norm_path in FULL_REPO_TRIGGER_PATHS:
        return True
    if not norm_path.endswith((".py", ".pyi")):
        return False
    return norm_path == "sandbox_cli.py" or norm_path.startswith(
        ("smart_autosorter/", "scripts/", "tests/", ".agents/")
    )


def _resolve_cli_mode(
    targets: Sequence[str],
    explicit_paths: Sequence[str] | None,
    pyproject_path: Path,
    root: Path,
    *,
    from_pre_commit: bool = False,
) -> tuple[Path | None, list[str] | None, bool]:
    """Classify CLI positional/path arguments into (report_path, scoped_paths, skip_commit).

    Returns:
      - ``(report_path, None, False)`` when evaluating a pre-generated GitLab JSON report.
      - ``(None, None, False)`` when running a full-repository check.
      - ``(None, scoped_paths, False)`` when running a scoped check (expanded to callers).
      - ``(None, [], True)`` when ``--from-pre-commit`` sees a non-Python commit.
    """
    configured_base = _configured_baseline_path(pyproject_path)
    trigger_paths = set(CONFIG_TRIGGER_PATHS)
    if configured_base is not None:
        trigger_paths.add(_normalize_path(str(configured_base), root))

    if not from_pre_commit and explicit_paths is None and len(targets) == 1:
        single_raw = targets[0]
        single_norm = _normalize_path(single_raw, root)
        if (
            not single_raw.endswith((".py", ".pyi"))
            and single_norm not in trigger_paths
        ):
            return Path(single_raw), None, False

    deleted_paths: list[str] = []
    if from_pre_commit:
        deleted_paths = [
            path
            for path in _staged_deleted_paths(root)
            if _is_relevant_deleted_path(path, trigger_paths)
        ]

    combined = list(targets) + list(explicit_paths or []) + deleted_paths
    if not combined:
        if from_pre_commit:
            return None, [], True
        return None, None, False

    normalized = [_normalize_path(item, root) for item in combined]
    full_repo_triggers = trigger_paths | FULL_REPO_TRIGGER_PATHS
    if any(norm in full_repo_triggers for norm in normalized):
        return None, None, False

    py_paths: list[str] = []
    seen: set[str] = set()
    for norm in normalized:
        if norm.endswith((".py", ".pyi")) and norm not in seen:
            seen.add(norm)
            py_paths.append(norm)

    if not py_paths:
        if from_pre_commit:
            return None, [], True
        return None, [], False

    reverse_deps, discovered_py_files = build_reverse_import_graph(
        root, extra_paths=py_paths
    )
    tracked_py_count = _count_tracked_python_files(root)
    total_py_count = tracked_py_count or (
        len(discovered_py_files) if len(discovered_py_files) >= 2 else 0
    )
    if total_py_count >= 2 and len(py_paths) * 2 > total_py_count:
        return None, None, False

    expanded_paths = expand_reverse_dependents(py_paths, reverse_deps)
    if total_py_count >= 20 and len(expanded_paths) * 2 > total_py_count:
        return None, None, False

    return None, expanded_paths, False


def main(argv: list[str] | None = None, *, repo_root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Fail when ty reports errors, new warnings, forbidden suppressions, "
            "or stale ceilings across linux, darwin, and win32."
        ),
    )
    parser.add_argument(
        "targets",
        nargs="*",
        default=[],
        help=(
            "Optional pre-generated ty GitLab JSON report path, or staged file "
            "paths to check across linux, darwin, and win32"
        ),
    )
    parser.add_argument(
        "--paths",
        nargs="*",
        default=None,
        help="Optional explicit list of staged file paths to scope ty check",
    )
    parser.add_argument(
        "--platform",
        default=None,
        help=(
            "Optional single target platform passed to ty check "
            "(defaults to checking linux, darwin, and win32 concurrently)"
        ),
    )
    parser.add_argument(
        "--from-pre-commit",
        action="store_true",
        help=(
            "Run in pre-commit hook mode: inspect staged deletions, skip non-Python "
            "commits, and expand staged modules to reverse dependents"
        ),
    )
    parser.add_argument(
        "--deleted-only",
        action="store_true",
        help=(
            "Exit 0 immediately unless staged Git deletions match a tracked Python "
            "or configuration path; otherwise run --from-pre-commit type checks"
        ),
    )
    parser.add_argument(
        "--github-annotations",
        action="store_true",
        help="Emit GitHub Actions ::error workflow annotations on failure",
    )
    parser.add_argument(
        "--sync-baseline",
        action="store_true",
        help=(
            "Run ty across linux, darwin, and win32 and rewrite tests/ty_baseline.json "
            "with deterministic (file, rule) ceilings"
        ),
    )

    if argv is None:
        args_list = sys.argv[1:]
    elif argv and (
        argv[0] == "prog" or argv[0] == sys.argv[0] or argv[0].endswith(".py")
    ):
        args_list = argv[1:]
    else:
        args_list = argv

    try:
        args = parser.parse_args(args_list)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 0

    root = (repo_root or REPO_ROOT).resolve()
    pyproject_path = root / "pyproject.toml"
    if not pyproject_path.is_file():
        print(f"Error: pyproject.toml not found at {pyproject_path}", file=sys.stderr)
        return 1

    if args.sync_baseline:
        if (
            args.platform is not None
            or args.targets
            or args.paths is not None
            or args.from_pre_commit
        ):
            print(
                "Error: --sync-baseline cannot be combined with --platform, "
                "--from-pre-commit, or scoped file paths; it always checks the "
                "full repository across "
                f"{', '.join(PLATFORMS)}.",
                file=sys.stderr,
            )
            return 1
        parallel_results = run_ty_reports_parallel(root, PLATFORMS)
        sync_reports: dict[str, list[dict[str, Any]]] = {}
        for plat, (_plat_exit, maybe_report, err_text) in parallel_results.items():
            if maybe_report is None:
                print(
                    f"Error running ty check (--platform {plat}): {err_text}",
                    file=sys.stderr,
                )
                return 1
            sync_reports[plat] = maybe_report

        ceilings = load_ceilings(pyproject_path)
        written_path, synced_map, sync_failures = sync_baseline(
            sync_reports, pyproject_path, root
        )
        if sync_failures:
            print("\nty baseline sync failed:", file=sys.stderr)
            for failure in sync_failures:
                print(f"  {failure}", file=sys.stderr)
            return 1

        post_failures = check_baseline(pyproject_path, repo_root=root) + check(
            sync_reports,
            ceilings,
            repo_root=root,
            baseline_ceilings=synced_map,
            enforce_ratchet=True,
        )
        if post_failures:
            print("\nty warning ratchet failed after baseline sync:", file=sys.stderr)
            for failure in post_failures:
                print(f"  {failure}", file=sys.stderr)
            return 1

        rel_written = _normalize_path(str(written_path), root)
        total_rules = sum(len(rules) for rules in synced_map.values())
        print(
            f"Synced {rel_written} across {', '.join(PLATFORMS)} "
            f"({len(synced_map)} test files, {total_rules} (file, rule) ceilings)."
        )
        return 0

    if args.deleted_only:
        configured_base = _configured_baseline_path(pyproject_path)
        trigger_paths = set(CONFIG_TRIGGER_PATHS)
        if configured_base is not None:
            trigger_paths.add(_normalize_path(str(configured_base), root))
        relevant_deleted = [
            path
            for path in _staged_deleted_paths(root)
            if _is_relevant_deleted_path(path, trigger_paths)
        ]
        if not relevant_deleted:
            return 0
        args.from_pre_commit = True

    report_path, scoped_paths, skip_commit = _resolve_cli_mode(
        args.targets,
        args.paths,
        pyproject_path,
        root,
        from_pre_commit=args.from_pre_commit,
    )
    if skip_commit:
        return 0

    ceilings = load_ceilings(pyproject_path)
    baseline_ceilings = load_baseline_ceilings(pyproject_path, repo_root=root)
    baseline_failures = check_baseline(pyproject_path, repo_root=root)

    ty_exits: list[int] = []
    enforce_ratchet = True
    ratchet_paths: list[str] | None = None
    report_data: list[dict[str, Any]] | dict[str, list[dict[str, Any]]]

    if report_path is not None:
        if not report_path.exists():
            print(
                f"Error: ty report does not exist: {report_path}",
                file=sys.stderr,
            )
            return 1
        if not report_path.is_file():
            print(
                f"Error: ty report is not a regular file: {report_path}",
                file=sys.stderr,
            )
            return 1
        with open(report_path, encoding="utf-8") as fh:
            loaded = json.load(fh)
        if not isinstance(loaded, (list, dict)):
            print(
                f"Error: unexpected ty report payload in {report_path}",
                file=sys.stderr,
            )
            return 1
        report_data = loaded
        check_root: Path | None = repo_root
    elif scoped_paths is not None:
        check_root = root
        missing_scoped = [
            rel_p for rel_p in scoped_paths if not (root / rel_p).is_file()
        ]
        tracked_ceiling_paths = {_normalize_path(p, root) for p in ceilings} | {
            _normalize_path(p, root) for p in baseline_ceilings
        }
        if (
            not args.from_pre_commit
            and missing_scoped
            and len(missing_scoped) == len(scoped_paths)
            and not any(rel_p in tracked_ceiling_paths for rel_p in missing_scoped)
        ):
            print(
                f"Error: target Python file does not exist: {missing_scoped[0]}",
                file=sys.stderr,
            )
            return 1
        active_paths = [rel_p for rel_p in scoped_paths if (root / rel_p).is_file()]
        if args.platform is not None:
            enforce_ratchet = False
            ratchet_paths = None
        else:
            enforce_ratchet = True
            ratchet_paths = active_paths
        if not active_paths:
            report_data = (
                [] if args.platform is not None else {plat: [] for plat in PLATFORMS}
            )
        elif args.platform is not None:
            ty_exit, maybe_report, err_text = run_ty_report(
                root, platform=args.platform, paths=active_paths
            )
            if maybe_report is None:
                print(f"Error running ty check: {err_text}", file=sys.stderr)
                return 1
            ty_exits.append(ty_exit)
            report_data = maybe_report
        else:
            parallel_results = run_ty_reports_parallel(
                root, PLATFORMS, paths=active_paths
            )
            platform_reports: dict[str, list[dict[str, Any]]] = {}
            for plat, (plat_exit, maybe_report, err_text) in parallel_results.items():
                if maybe_report is None:
                    print(
                        f"Error running ty check (--platform {plat}): {err_text}",
                        file=sys.stderr,
                    )
                    return 1
                ty_exits.append(plat_exit)
                platform_reports[plat] = maybe_report
            report_data = platform_reports
    elif args.platform is not None:
        ty_exit, maybe_report, err_text = run_ty_report(root, platform=args.platform)
        if maybe_report is None:
            print(f"Error running ty check: {err_text}", file=sys.stderr)
            return 1
        ty_exits.append(ty_exit)
        report_data = maybe_report
        check_root = root
        enforce_ratchet = False
    else:
        parallel_results = run_ty_reports_parallel(root, PLATFORMS)
        platform_reports = {}
        for plat, (plat_exit, maybe_report, err_text) in parallel_results.items():
            if maybe_report is None:
                print(
                    f"Error running ty check (--platform {plat}): {err_text}",
                    file=sys.stderr,
                )
                return 1
            ty_exits.append(plat_exit)
            platform_reports[plat] = maybe_report
        report_data = platform_reports
        check_root = root

    failures = baseline_failures + check(
        report_data,
        ceilings,
        repo_root=check_root,
        baseline_ceilings=baseline_ceilings,
        enforce_ratchet=enforce_ratchet,
        ratchet_paths=ratchet_paths,
    )
    nonzero_exits = [code for code in ty_exits if code != 0]
    if nonzero_exits and not failures and not baseline_ceilings:
        failures.append(f"ty check exited with non-zero status {nonzero_exits[0]}")

    for module, ceiling in sorted(ceilings.items()):
        print(f"{module}: ceiling {ceiling}")

    if failures:
        if args.github_annotations:
            _emit_github_annotations(failures)
        print("\nty warning ratchet failed:")
        for failure in failures:
            print(f"  {failure}")
        return 1

    if isinstance(report_data, Mapping):
        max_warnings = max(
            (
                sum(
                    1
                    for item in items
                    if str(item.get("severity", "major")).lower() in WARNING_SEVERITIES
                )
                for items in report_data.values()
            ),
            default=0,
        )
        platforms_label = ", ".join(report_data.keys())
        print(
            f"\nAll {len(ceilings)} ty warning ceilings matched across "
            f"{platforms_label} (max {max_warnings} warnings, 0 unbaselined errors)."
        )
    else:
        total_warnings = sum(
            1
            for item in report_data
            if str(item.get("severity", "major")).lower() in WARNING_SEVERITIES
        )
        print(
            f"\nAll {len(ceilings)} ty warning ceilings matched "
            f"({total_warnings} warnings, 0 unbaselined errors)."
        )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
