#!/usr/bin/env python3
"""Validate and synchronize pyproject.toml, uv.lock, and .github/dependabot.yml contracts.

Runs completely offline using standard library ``tomllib`` and ``pyyaml``:

1. ``pyproject.toml`` routes Linux and Windows ``torch`` and ``torchvision`` to
   the explicit ``pytorch-cpu`` index, overrides ``torchvision``, and excludes
   ``triton``.
2. `uv.lock` contains zero GPU packages (`triton`, `nvidia-*`, `cuda-*`)
   and keeps Linux/Windows `torch` and `torchvision` on `+cpu` wheels from
   the `pytorch-cpu` index while keeping macOS on PyPI.
3. ``.github/dependabot.yml`` isolates every locked ``0.x`` package from
   ``uv.lock`` (excluding ``smart-autosorter`` and editable/virtual local
   entries) in sorted ``python-minor-patch.exclude-patterns`` and matching
   ``python-zero-major-patch.patterns``.

Defaults to read-only ``--check`` mode. Pass ``--sync-dependabot`` to
deterministically update the sorted ``0.x`` lists in ``.github/dependabot.yml``
while preserving unrelated YAML sections and comments.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
DEFAULT_UV_LOCK_PATH = REPO_ROOT / "uv.lock"
DEFAULT_DEPENDABOT_PATH = REPO_ROOT / ".github" / "dependabot.yml"

PYTORCH_CPU_INDEX_NAME = "pytorch-cpu"
PYTORCH_CPU_INDEX_URL = "https://download.pytorch.org/whl/cpu"
PYPI_REGISTRY_URL = "https://pypi.org/simple"

ALLOWED_DEPENDABOT_TOP_KEYS = frozenset(
    {
        "version",
        "updates",
        "registries",
        "enable-beta-ecosystems",
    }
)
ALLOWED_DEPENDABOT_UPDATE_KEYS = frozenset(
    {
        "package-ecosystem",
        "directory",
        "directories",
        "exclude-paths",
        "schedule",
        "cooldown",
        "open-pull-requests-limit",
        "labels",
        "groups",
        "ignore",
        "allow",
    }
)
MAX_DEPENDABOT_OPEN_PRS_BY_ECOSYSTEM: dict[str, int] = {
    "uv": 5,
    "github-actions": 2,
}
ALLOWED_DEPENDABOT_COOLDOWN_KEYS = frozenset(
    {
        "default-days",
        "semver-major-days",
        "semver-minor-days",
        "semver-patch-days",
        "include",
        "exclude",
    }
)
_COOLDOWN_OPTIONAL_DAY_KEYS = (
    "semver-major-days",
    "semver-minor-days",
    "semver-patch-days",
)
_COOLDOWN_PATTERN_LIST_KEYS = ("include", "exclude")
ALLOWED_DEPENDABOT_GROUP_KEYS = frozenset(
    {
        "patterns",
        "exclude-patterns",
        "update-types",
        "dependency-type",
        "applies-to",
    }
)

SYNC_REMEDIATION_CMD = (
    "uv run python scripts/validate_lockfile_contracts.py --sync-dependabot"
)


def normalize_package_name(name: str) -> str:
    """Normalize a Python distribution name according to PEP 503."""
    return re.sub(r"[-_.]+", "-", name).strip().lower()


def validate_pyproject_cpu_routing(pyproject_data: Any) -> list[str]:
    """Validate that pyproject.toml routes Linux/Windows PyTorch to CPU and excludes triton."""
    errors: list[str] = []
    if not isinstance(pyproject_data, dict):
        return ["pyproject.toml: expected top-level TOML table."]

    tool_cfg = pyproject_data.get("tool")
    uv_cfg = tool_cfg.get("uv") if isinstance(tool_cfg, dict) else None
    if not isinstance(uv_cfg, dict):
        return ["pyproject.toml: missing [tool.uv] configuration table."]

    override_deps = uv_cfg.get("override-dependencies")
    if not isinstance(override_deps, list) or "torchvision" not in override_deps:
        errors.append(
            "pyproject.toml: [tool.uv].override-dependencies must include 'torchvision'."
        )

    exclude_deps = uv_cfg.get("exclude-dependencies")
    normalized_excludes = (
        {normalize_package_name(str(dep)) for dep in exclude_deps}
        if isinstance(exclude_deps, list)
        else set()
    )
    if "triton" not in normalized_excludes:
        errors.append(
            "pyproject.toml: [tool.uv].exclude-dependencies must include 'triton'."
        )

    indexes = uv_cfg.get("index")
    if not isinstance(indexes, list):
        errors.append("pyproject.toml: missing [[tool.uv.index]] entries.")
    else:
        cpu_indexes = [
            idx
            for idx in indexes
            if isinstance(idx, dict) and idx.get("name") == PYTORCH_CPU_INDEX_NAME
        ]
        if len(cpu_indexes) != 1:
            errors.append(
                f"pyproject.toml: expected exactly one [[tool.uv.index]] named '{PYTORCH_CPU_INDEX_NAME}', found {len(cpu_indexes)}."
            )
        else:
            cpu_idx = cpu_indexes[0]
            if cpu_idx.get("url") != PYTORCH_CPU_INDEX_URL:
                errors.append(
                    f"pyproject.toml: '{PYTORCH_CPU_INDEX_NAME}' index url must be '{PYTORCH_CPU_INDEX_URL}', got {cpu_idx.get('url')!r}."
                )
            if cpu_idx.get("explicit") is not True:
                errors.append(
                    f"pyproject.toml: '{PYTORCH_CPU_INDEX_NAME}' index must set explicit = true."
                )

    sources = uv_cfg.get("sources")
    if not isinstance(sources, dict):
        errors.append("pyproject.toml: missing [tool.uv.sources] table.")
    else:
        for pkg_name in ("torch", "torchvision"):
            pkg_sources = sources.get(pkg_name)
            if not isinstance(pkg_sources, list) or len(pkg_sources) != 1:
                errors.append(
                    f"pyproject.toml: [tool.uv.sources].{pkg_name} must be a single-entry list."
                )
                continue
            entry = pkg_sources[0]
            if not isinstance(entry, dict):
                errors.append(
                    f"pyproject.toml: [tool.uv.sources].{pkg_name}[0] must be a table."
                )
                continue
            if entry.get("index") != PYTORCH_CPU_INDEX_NAME:
                errors.append(
                    f"pyproject.toml: [tool.uv.sources].{pkg_name} must route to index '{PYTORCH_CPU_INDEX_NAME}'."
                )
            marker = str(entry.get("marker", ""))
            if "sys_platform == 'linux'" not in marker or (
                "sys_platform == 'win32'" not in marker
            ):
                errors.append(
                    f"pyproject.toml: [tool.uv.sources].{pkg_name} marker must target both 'linux' and 'win32', got {marker!r}."
                )
            if "darwin" in marker:
                errors.append(
                    f"pyproject.toml: [tool.uv.sources].{pkg_name} marker must keep macOS ('darwin') on PyPI, got {marker!r}."
                )

    return errors


def validate_uv_lock_cpu_routing(lock_data: Any) -> list[str]:
    """Validate that uv.lock excludes GPU packages and routes PyTorch CPU wheels properly."""
    errors: list[str] = []
    if not isinstance(lock_data, dict):
        return ["uv.lock: expected top-level TOML table."]

    packages = lock_data.get("package")
    if not isinstance(packages, list):
        return ["uv.lock: missing [[package]] list."]

    dict_packages = [pkg for pkg in packages if isinstance(pkg, dict)]
    pkg_names = {
        normalize_package_name(str(pkg.get("name", "")))
        for pkg in dict_packages
        if pkg.get("name")
    }
    gpu_packages = sorted(
        name
        for name in pkg_names
        if name == "triton" or name.startswith(("nvidia-", "cuda-"))
    )
    if gpu_packages:
        errors.append(
            f"uv.lock: unexpected GPU packages present: {', '.join(gpu_packages)}."
        )

    for pkg_name in ("torch", "torchvision"):
        entries = [
            pkg
            for pkg in dict_packages
            if normalize_package_name(str(pkg.get("name", ""))) == pkg_name
        ]
        cpu_entries = [
            pkg
            for pkg in entries
            if isinstance(pkg.get("source"), dict)
            and pkg["source"].get("registry") == PYTORCH_CPU_INDEX_URL
        ]
        pypi_entries = [
            pkg
            for pkg in entries
            if isinstance(pkg.get("source"), dict)
            and pkg["source"].get("registry") == PYPI_REGISTRY_URL
        ]
        if len(cpu_entries) != 1:
            errors.append(
                f"uv.lock: expected 1 '{PYTORCH_CPU_INDEX_NAME}' entry for '{pkg_name}', found {len(cpu_entries)}."
            )
        elif "+cpu" not in str(cpu_entries[0].get("version", "")):
            errors.append(
                f"uv.lock: '{pkg_name}' entry from '{PYTORCH_CPU_INDEX_NAME}' must use a '+cpu' version, got {cpu_entries[0].get('version')!r}."
            )
        if len(pypi_entries) != 1:
            errors.append(
                f"uv.lock: expected 1 macOS PyPI entry for '{pkg_name}', found {len(pypi_entries)}."
            )

    return errors


def extract_locked_zero_major_packages(lock_data: Any) -> set[str]:
    """Extract normalized 0.x package names from uv.lock excluding local/editable entries."""
    if not isinstance(lock_data, dict):
        return set()

    locked_zero_x: set[str] = set()
    for pkg in lock_data.get("package", []):
        if not isinstance(pkg, dict):
            continue
        source = pkg.get("source")
        if isinstance(source, dict) and (
            source.get("virtual") == "." or source.get("editable") == "."
        ):
            continue
        name = normalize_package_name(str(pkg.get("name", "")))
        version = str(pkg.get("version", "")).strip()
        if name and name != "smart-autosorter" and version.startswith("0."):
            locked_zero_x.add(name)
    return locked_zero_x


def _validate_dependabot_schema(
    dependabot_data: Any,
) -> tuple[list[str], dict[str, Any] | None]:
    """Validate .github/dependabot.yml schema and return errors plus the uv update entry."""
    errors: list[str] = []
    if not isinstance(dependabot_data, dict):
        return [".github/dependabot.yml: expected top-level YAML mapping."], None

    if dependabot_data.get("version") != 2:
        errors.append(
            f".github/dependabot.yml: expected version == 2, got {dependabot_data.get('version')!r}."
        )

    unknown_top = sorted(set(dependabot_data.keys()) - ALLOWED_DEPENDABOT_TOP_KEYS)
    if unknown_top:
        errors.append(
            f".github/dependabot.yml: unexpected top-level keys: {', '.join(unknown_top)}."
        )

    updates = dependabot_data.get("updates")
    if not isinstance(updates, list) or not updates:
        errors.append(".github/dependabot.yml: 'updates' must be a non-empty list.")
        return errors, None

    uv_entry: dict[str, Any] | None = None
    for idx, entry in enumerate(updates):
        if not isinstance(entry, dict):
            errors.append(
                f".github/dependabot.yml: updates[{idx}] must be a YAML mapping."
            )
            continue
        unknown_update_keys = sorted(set(entry.keys()) - ALLOWED_DEPENDABOT_UPDATE_KEYS)
        if unknown_update_keys:
            errors.append(
                f".github/dependabot.yml: updates[{idx}] has unexpected keys: {', '.join(unknown_update_keys)}."
            )

        schedule = entry.get("schedule")
        if schedule is None:
            errors.append(
                f".github/dependabot.yml: updates[{idx}] missing required 'schedule' mapping."
            )
        elif not isinstance(schedule, dict):
            errors.append(
                f".github/dependabot.yml: updates[{idx}].schedule must be a YAML mapping."
            )
        else:
            interval = schedule.get("interval")
            if not isinstance(interval, str) or not interval.strip():
                errors.append(
                    f".github/dependabot.yml: updates[{idx}].schedule.interval must be a non-empty string."
                )
            elif interval.strip().lower() == "daily":
                errors.append(
                    f".github/dependabot.yml: updates[{idx}].schedule.interval must not be 'daily'; use 'weekly' or slower."
                )

        cooldown = entry.get("cooldown")
        if cooldown is None:
            errors.append(
                f".github/dependabot.yml: updates[{idx}] missing required 'cooldown' mapping."
            )
        elif not isinstance(cooldown, dict):
            errors.append(
                f".github/dependabot.yml: updates[{idx}].cooldown must be a YAML mapping."
            )
        else:
            unknown_cooldown_keys = sorted(
                set(cooldown.keys()) - ALLOWED_DEPENDABOT_COOLDOWN_KEYS
            )
            if unknown_cooldown_keys:
                errors.append(
                    f".github/dependabot.yml: updates[{idx}].cooldown has unexpected keys: {', '.join(unknown_cooldown_keys)}."
                )
            default_days = cooldown.get("default-days")
            if (
                not isinstance(default_days, int)
                or isinstance(default_days, bool)
                or default_days <= 0
            ):
                errors.append(
                    f".github/dependabot.yml: updates[{idx}].cooldown.default-days must be a positive integer, got {default_days!r}."
                )
            for day_key in _COOLDOWN_OPTIONAL_DAY_KEYS:
                if day_key in cooldown:
                    day_val = cooldown[day_key]
                    if (
                        not isinstance(day_val, int)
                        or isinstance(day_val, bool)
                        or day_val < 0
                    ):
                        errors.append(
                            f".github/dependabot.yml: updates[{idx}].cooldown.{day_key} must be a non-negative integer, got {day_val!r}."
                        )
            for list_key in _COOLDOWN_PATTERN_LIST_KEYS:
                if list_key in cooldown:
                    list_val = cooldown[list_key]
                    if not isinstance(list_val, list) or not all(
                        isinstance(item, str) and item.strip() for item in list_val
                    ):
                        errors.append(
                            f".github/dependabot.yml: updates[{idx}].cooldown.{list_key} must be a list of non-empty strings."
                        )

        open_pr_limit = entry.get("open-pull-requests-limit")
        if open_pr_limit is None:
            errors.append(
                f".github/dependabot.yml: updates[{idx}] missing required 'open-pull-requests-limit' integer."
            )
        elif (
            not isinstance(open_pr_limit, int)
            or isinstance(open_pr_limit, bool)
            or open_pr_limit <= 0
        ):
            errors.append(
                f".github/dependabot.yml: updates[{idx}].open-pull-requests-limit must be a positive integer, got {open_pr_limit!r}."
            )
        else:
            ecosystem = entry.get("package-ecosystem")
            max_limit = (
                MAX_DEPENDABOT_OPEN_PRS_BY_ECOSYSTEM.get(ecosystem)
                if isinstance(ecosystem, str)
                else None
            )
            if max_limit is not None and open_pr_limit > max_limit:
                errors.append(
                    f".github/dependabot.yml: updates[{idx}] ({ecosystem}) open-pull-requests-limit "
                    f"must be <= {max_limit}, got {open_pr_limit}."
                )

        groups = entry.get("groups")
        if groups is not None:
            if not isinstance(groups, dict):
                errors.append(
                    f".github/dependabot.yml: updates[{idx}].groups must be a YAML mapping."
                )
            else:
                for grp_name, grp in groups.items():
                    if not isinstance(grp, dict):
                        errors.append(
                            f".github/dependabot.yml: group '{grp_name}' must be a YAML mapping."
                        )
                        continue
                    unknown_grp_keys = sorted(
                        set(grp.keys()) - ALLOWED_DEPENDABOT_GROUP_KEYS
                    )
                    if unknown_grp_keys:
                        errors.append(
                            f".github/dependabot.yml: group '{grp_name}' has unexpected keys: {', '.join(unknown_grp_keys)}."
                        )
        if entry.get("package-ecosystem") == "uv" and uv_entry is None:
            uv_entry = entry

    if uv_entry is None:
        errors.append(
            ".github/dependabot.yml: missing package-ecosystem: 'uv' entry in updates."
        )
        return errors, None

    if uv_entry.get("directory") != "/":
        errors.append(
            f".github/dependabot.yml: uv entry directory must be '/', got {uv_entry.get('directory')!r}."
        )
    exclude_paths = uv_entry.get("exclude-paths")
    if not isinstance(exclude_paths, list) or "offline_bundle/**" not in exclude_paths:
        errors.append(
            ".github/dependabot.yml: uv entry exclude-paths must include 'offline_bundle/**'."
        )

    groups = uv_entry.get("groups")
    if not isinstance(groups, dict):
        errors.append(".github/dependabot.yml: uv entry missing 'groups' mapping.")
        return errors, None

    minor_patch_grp = groups.get("python-minor-patch")
    zero_major_grp = groups.get("python-zero-major-patch")
    if not isinstance(minor_patch_grp, dict):
        errors.append(
            ".github/dependabot.yml: missing 'python-minor-patch' group under uv."
        )
    else:
        if minor_patch_grp.get("patterns") != ["*"]:
            errors.append(
                ".github/dependabot.yml: python-minor-patch.patterns must be ['*']."
            )
        update_types = minor_patch_grp.get("update-types")
        if not isinstance(update_types, list) or set(update_types) != {
            "patch",
            "minor",
        }:
            errors.append(
                ".github/dependabot.yml: python-minor-patch.update-types must be ['patch', 'minor']."
            )
        raw_excluded = minor_patch_grp.get("exclude-patterns")
        if raw_excluded is not None and not isinstance(raw_excluded, list):
            errors.append(
                ".github/dependabot.yml: python-minor-patch.exclude-patterns must be a list."
            )

    if not isinstance(zero_major_grp, dict):
        errors.append(
            ".github/dependabot.yml: missing 'python-zero-major-patch' group under uv."
        )
    else:
        if zero_major_grp.get("update-types") != ["patch"]:
            errors.append(
                ".github/dependabot.yml: python-zero-major-patch.update-types must be ['patch']."
            )
        raw_zero = zero_major_grp.get("patterns")
        if raw_zero is not None and not isinstance(raw_zero, list):
            errors.append(
                ".github/dependabot.yml: python-zero-major-patch.patterns must be a list."
            )

    return errors, uv_entry


def validate_dependabot_zero_major_groups(
    dependabot_data: Any,
    locked_zero_x: set[str],
) -> list[str]:
    """Validate .github/dependabot.yml schema and 0.x package isolation against uv.lock."""
    errors, uv_entry = _validate_dependabot_schema(dependabot_data)
    if uv_entry is None:
        return errors

    groups = uv_entry.get("groups")
    if not isinstance(groups, dict):
        return errors
    minor_patch_grp = groups.get("python-minor-patch")
    zero_major_grp = groups.get("python-zero-major-patch")
    if not isinstance(minor_patch_grp, dict) or not isinstance(zero_major_grp, dict):
        return errors

    raw_excluded = minor_patch_grp.get("exclude-patterns")
    raw_zero_patterns = zero_major_grp.get("patterns")
    if not isinstance(raw_excluded, list) or not isinstance(raw_zero_patterns, list):
        return errors

    excluded = [normalize_package_name(str(p)) for p in raw_excluded]
    zero_patterns = [normalize_package_name(str(p)) for p in raw_zero_patterns]

    if excluded != sorted(set(excluded)):
        errors.append(
            ".github/dependabot.yml: python-minor-patch.exclude-patterns must be unique and sorted. "
            f"Run '{SYNC_REMEDIATION_CMD}'."
        )

    if zero_patterns != excluded:
        errors.append(
            ".github/dependabot.yml: python-zero-major-patch.patterns must match "
            f"python-minor-patch.exclude-patterns. Run '{SYNC_REMEDIATION_CMD}'."
        )

    missing_exclusions = sorted(locked_zero_x - set(excluded))
    if missing_exclusions:
        errors.append(
            ".github/dependabot.yml: 0.x packages in uv.lock missing from "
            f"python-minor-patch.exclude-patterns / python-zero-major-patch.patterns: "
            f"{', '.join(missing_exclusions)}. Run '{SYNC_REMEDIATION_CMD}'."
        )

    return errors


def _line_indent(line: str) -> int:
    """Return the number of leading spaces on a line."""
    return len(line) - len(line.lstrip(" "))


def _replace_yaml_group_list(
    lines: list[str],
    *,
    group_name: str,
    list_key: str,
    items: list[str],
) -> list[str]:
    """Replace a list under the uv ecosystem's groups.<group_name>.<list_key> in-place."""
    uv_idx: int | None = None
    uv_item_indent = 0
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if re.match(
            r'^-\s+package-ecosystem\s*:\s*["\']?uv["\']?\s*(#.*)?$',
            stripped,
        ):
            uv_idx = idx
            uv_item_indent = _line_indent(line)
            break
    if uv_idx is None:
        raise ValueError(
            ".github/dependabot.yml: could not locate '- package-ecosystem: \"uv\"' block."
        )

    uv_end = len(lines)
    for idx in range(uv_idx + 1, len(lines)):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = _line_indent(lines[idx])
        if indent < uv_item_indent or (
            indent == uv_item_indent and stripped.startswith("-")
        ):
            uv_end = idx
            break

    groups_idx: int | None = None
    groups_indent = 0
    for idx in range(uv_idx + 1, uv_end):
        stripped = lines[idx].strip()
        if re.match(r"^groups\s*:\s*(#.*)?$", stripped):
            groups_idx = idx
            groups_indent = _line_indent(lines[idx])
            break
    if groups_idx is None:
        raise ValueError(
            ".github/dependabot.yml: could not locate 'groups:' under uv entry."
        )

    groups_end = uv_end
    for idx in range(groups_idx + 1, uv_end):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith("#"):
            continue
        if _line_indent(lines[idx]) <= groups_indent:
            groups_end = idx
            break

    group_idx: int | None = None
    group_indent = 0
    group_pattern = re.compile(rf"^{re.escape(group_name)}\s*:\s*(#.*)?$")
    for idx in range(groups_idx + 1, groups_end):
        stripped = lines[idx].strip()
        if group_pattern.match(stripped):
            group_idx = idx
            group_indent = _line_indent(lines[idx])
            break
    if group_idx is None:
        raise ValueError(
            f".github/dependabot.yml: could not locate group '{group_name}' under uv.groups."
        )

    group_end = groups_end
    for idx in range(group_idx + 1, groups_end):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith("#"):
            continue
        if _line_indent(lines[idx]) <= group_indent:
            group_end = idx
            break

    key_idx: int | None = None
    key_indent = 0
    key_pattern = re.compile(rf"^{re.escape(list_key)}\s*:(.*)$")
    for idx in range(group_idx + 1, group_end):
        stripped = lines[idx].strip()
        if stripped.startswith("#"):
            continue
        if _line_indent(lines[idx]) > group_indent and key_pattern.match(stripped):
            key_idx = idx
            key_indent = _line_indent(lines[idx])
            break
    if key_idx is None:
        raise ValueError(
            f".github/dependabot.yml: could not locate '{list_key}:' inside group '{group_name}'."
        )

    # Determine end of this list block (excluding trailing comments/blank lines
    # that belong to the next sibling key).
    block_end = key_idx + 1
    first_item_indent: int | None = None
    for idx in range(key_idx + 1, group_end):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = _line_indent(lines[idx])
        if indent <= key_indent:
            break
        if stripped.startswith("-"):
            if first_item_indent is None:
                first_item_indent = indent
            block_end = idx + 1
        else:
            break

    item_indent = first_item_indent if first_item_indent is not None else key_indent + 2
    if items:
        replacement = [f"{' ' * key_indent}{list_key}:"] + [
            f'{" " * item_indent}- "{pkg}"' for pkg in items
        ]
    else:
        replacement = [f"{' ' * key_indent}{list_key}: []"]

    return lines[:key_idx] + replacement + lines[block_end:]


def sync_dependabot_zero_major_groups(
    dependabot_path: Path,
    locked_zero_x: set[str],
) -> bool:
    """Deterministically sync sorted 0.x lists in .github/dependabot.yml.

    Returns True if the file was modified on disk, False if already in sync.
    Raises ValueError on schema errors.
    """
    raw_text = dependabot_path.read_text(encoding="utf-8")
    normalized_text = raw_text.replace("\r\n", "\n")
    try:
        dependabot_data = yaml.safe_load(normalized_text)
    except yaml.YAMLError as exc:
        raise ValueError(f".github/dependabot.yml: invalid YAML: {exc}") from exc

    schema_errors, uv_entry = _validate_dependabot_schema(dependabot_data)
    if schema_errors or uv_entry is None:
        raise ValueError("\n".join(schema_errors))

    groups = uv_entry["groups"]
    minor_patch_grp = groups["python-minor-patch"]
    zero_major_grp = groups["python-zero-major-patch"]
    raw_excluded = minor_patch_grp.get("exclude-patterns") or []
    raw_zero = zero_major_grp.get("patterns") or []

    existing_excluded = [normalize_package_name(str(p)) for p in raw_excluded]
    existing_zero = [normalize_package_name(str(p)) for p in raw_zero]
    target_patterns = sorted(set(existing_excluded) | locked_zero_x)

    if (
        existing_excluded == target_patterns
        and existing_zero == target_patterns
        and raw_excluded == target_patterns
        and raw_zero == target_patterns
    ):
        return False

    lines = normalized_text.splitlines()
    lines = _replace_yaml_group_list(
        lines,
        group_name="python-minor-patch",
        list_key="exclude-patterns",
        items=target_patterns,
    )
    lines = _replace_yaml_group_list(
        lines,
        group_name="python-zero-major-patch",
        list_key="patterns",
        items=target_patterns,
    )
    updated_text = "\n".join(lines) + "\n"

    # Re-validate the rewritten YAML before touching disk.
    reparsed = yaml.safe_load(updated_text)
    post_errors = validate_dependabot_zero_major_groups(reparsed, locked_zero_x)
    if post_errors:
        raise ValueError(
            "Internal error: synced .github/dependabot.yml still fails validation:\n"
            + "\n".join(post_errors)
        )

    if updated_text == normalized_text:
        return False

    with open(dependabot_path, "w", encoding="utf-8", newline="\n") as f:
        f.write(updated_text)
    return True


def _load_toml(path: Path, label: str) -> Any:
    """Read and parse a TOML file, raising ValueError with context on failure."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"{label}: unable to read {path}: {exc}") from exc
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"{label}: invalid TOML in {path}: {exc}") from exc


def _load_yaml(path: Path, label: str) -> Any:
    """Read and parse a YAML file, raising ValueError with context on failure."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"{label}: unable to read {path}: {exc}") from exc
    try:
        return yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ValueError(f"{label}: invalid YAML in {path}: {exc}") from exc


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for validating or synchronizing lockfile and Dependabot contracts."""
    parser = argparse.ArgumentParser(
        description=(
            "Validate pyproject.toml, uv.lock, and .github/dependabot.yml "
            "CPU-only PyTorch and 0.x Dependabot isolation contracts."
        )
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--check",
        action="store_true",
        help="Validate contracts read-only without modifying files on disk (default).",
    )
    mode_group.add_argument(
        "--sync-dependabot",
        action="store_true",
        help=(
            "Deterministically update sorted 0.x package lists in "
            ".github/dependabot.yml from uv.lock."
        ),
    )
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=DEFAULT_PYPROJECT_PATH,
        help="Path to pyproject.toml (defaults to repository root).",
    )
    parser.add_argument(
        "--uv-lock",
        type=Path,
        default=DEFAULT_UV_LOCK_PATH,
        help="Path to uv.lock (defaults to repository root).",
    )
    parser.add_argument(
        "--dependabot",
        type=Path,
        default=DEFAULT_DEPENDABOT_PATH,
        help="Path to .github/dependabot.yml (defaults to repository root).",
    )
    args = parser.parse_args(argv)

    try:
        pyproject_data = _load_toml(args.pyproject, "pyproject.toml")
        lock_data = _load_toml(args.uv_lock, "uv.lock")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    locked_zero_x = extract_locked_zero_major_packages(lock_data)

    if args.sync_dependabot:
        try:
            updated = sync_dependabot_zero_major_groups(args.dependabot, locked_zero_x)
        except (OSError, ValueError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1

        errors = validate_pyproject_cpu_routing(
            pyproject_data
        ) + validate_uv_lock_cpu_routing(lock_data)
        if errors:
            for err in errors:
                print(f"Error: {err}", file=sys.stderr)
            return 1

        if updated:
            print(
                f"Synchronized 0.x Dependabot groups in {args.dependabot} "
                f"from {args.uv_lock}."
            )
        else:
            print("Lockfile and Dependabot contracts are already valid and up-to-date.")
        return 0

    try:
        dependabot_data = _load_yaml(args.dependabot, ".github/dependabot.yml")
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    errors = (
        validate_pyproject_cpu_routing(pyproject_data)
        + validate_uv_lock_cpu_routing(lock_data)
        + validate_dependabot_zero_major_groups(dependabot_data, locked_zero_x)
    )
    if errors:
        for err in errors:
            print(f"Error: {err}", file=sys.stderr)
        return 1

    print("Lockfile and Dependabot contracts are valid and up-to-date.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
