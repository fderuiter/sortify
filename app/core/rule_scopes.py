"""Central folder-scoped rule resolution, profile paths, and scoped settings views."""

from __future__ import annotations

import copy
import json
import ntpath
import os
import re
from pathlib import Path
from typing import Any

from app.core.policy_engine import canonicalize_condition_node

FOLDER_SCOPE_TOMBSTONE_KEYS: tuple[str, ...] = (
    "DELETED_KEYWORD_RULES",
    "DELETED_LEARNED_RULES",
    "DELETED_EXTENSION_CATEGORIES",
    "DELETED_POLICIES",
)

FOLDER_SCOPE_RULE_KEYS: tuple[str, ...] = (
    "KEYWORD_RULES",
    "DISABLED_KEYWORD_RULES",
    "LEARNED_RULES",
    "DISABLED_LEARNED_RULES",
    "EXTENSION_CATEGORIES",
    "DISABLED_EXTENSION_CATEGORIES",
    "POLICIES",
    *FOLDER_SCOPE_TOMBSTONE_KEYS,
)

_PAIRED_RULE_TABLES: dict[str, tuple[str, str, str]] = {
    "KEYWORD_RULES": (
        "KEYWORD_RULES",
        "DISABLED_KEYWORD_RULES",
        "DELETED_KEYWORD_RULES",
    ),
    "DISABLED_KEYWORD_RULES": (
        "KEYWORD_RULES",
        "DISABLED_KEYWORD_RULES",
        "DELETED_KEYWORD_RULES",
    ),
    "LEARNED_RULES": (
        "LEARNED_RULES",
        "DISABLED_LEARNED_RULES",
        "DELETED_LEARNED_RULES",
    ),
    "DISABLED_LEARNED_RULES": (
        "LEARNED_RULES",
        "DISABLED_LEARNED_RULES",
        "DELETED_LEARNED_RULES",
    ),
    "EXTENSION_CATEGORIES": (
        "EXTENSION_CATEGORIES",
        "DISABLED_EXTENSION_CATEGORIES",
        "DELETED_EXTENSION_CATEGORIES",
    ),
    "DISABLED_EXTENSION_CATEGORIES": (
        "EXTENSION_CATEGORIES",
        "DISABLED_EXTENSION_CATEGORIES",
        "DELETED_EXTENSION_CATEGORIES",
    ),
}

_WINDOWS_DRIVE_PREFIX_RE = re.compile(r"^[a-zA-Z]:[\\/]")


def normalize_folder_scope_key(folder_path: str | os.PathLike[str]) -> str:
    """Canonicalize a folder path for lookup and storage in ``FOLDER_RULE_SCOPES``."""
    if not isinstance(folder_path, (str, os.PathLike)):
        raise ValueError("Folder scope key must be a path string.")
    raw = os.fspath(folder_path).strip()
    if not raw:
        raise ValueError("Folder scope key cannot be empty.")
    if "\x00" in raw:
        raise ValueError("Folder scope key cannot contain null bytes.")

    # Preserve foreign Windows drive/UNC paths when loading cross-platform backups on POSIX
    if os.name != "nt" and (
        _WINDOWS_DRIVE_PREFIX_RE.match(raw) or raw.startswith("\\\\")
    ):
        norm_win = ntpath.normpath(raw).lower()
        if len(norm_win) > 3:
            norm_win = norm_win.rstrip("\\/")
        return norm_win

    expanded = os.path.expanduser(raw)
    resolved = os.path.realpath(os.path.abspath(expanded))
    return os.path.normcase(os.path.normpath(resolved))


def resolve_profile_settings_path(
    profile_name: str,
    app_dir: Path | None = None,
) -> Path:
    """Resolve ``~/.autosorter/profiles/<name>.json`` without mutating ``get_app_dir()``."""
    if not isinstance(profile_name, str):
        raise ValueError("Profile name must be a non-empty string.")
    cleaned = profile_name.strip()
    if not cleaned:
        raise ValueError("Profile name cannot be empty.")
    if "\x00" in cleaned:
        raise ValueError("Profile name cannot contain null bytes.")
    if (
        "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or ".." in cleaned
        or cleaned in (".", "..")
    ):
        raise ValueError(
            f"Invalid profile name '{profile_name}': path separators and traversal segments are forbidden."
        )
    stem = cleaned[:-5].strip() if cleaned.lower().endswith(".json") else cleaned
    if not stem or stem in (".", ".."):
        raise ValueError(f"Invalid profile name '{profile_name}'.")
    if app_dir is None:
        from app.config import _resolve_app_dir

        base_app_dir = _resolve_app_dir()
    else:
        base_app_dir = app_dir
    return base_app_dir / "profiles" / f"{stem}.json"


def list_profile_names(app_dir: Path | None = None) -> list[str]:
    """List discovered named configuration profiles under ``~/.autosorter/profiles/``.

    Returns sorted profile names (without the ``.json`` extension) for all valid
    JSON profile files in the profiles directory.
    """
    if app_dir is None:
        from app.config import _resolve_app_dir

        base_app_dir = _resolve_app_dir()
    else:
        base_app_dir = app_dir

    profiles_dir = base_app_dir / "profiles"
    if not profiles_dir.is_dir():
        return []

    discovered: dict[str, str] = {}
    try:
        entries = list(profiles_dir.iterdir())
    except OSError:
        return []

    for entry in entries:
        if not entry.is_file() or not entry.name.lower().endswith(".json"):
            continue
        stem = entry.name[:-5].strip()
        if not stem:
            continue
        try:
            resolve_profile_settings_path(stem, app_dir=base_app_dir)
        except ValueError:
            continue
        discovered.setdefault(stem.lower(), stem)

    return sorted(discovered.values(), key=lambda name: (name.lower(), name))


def resolve_profile_display_label(
    settings_or_path: Any,
    app_dir: Path | None = None,
) -> str:
    """Resolve a human-readable profile label for default, named, or custom settings paths.

    Returns ``"Default"`` for the standard ``settings.json`` path, the profile stem
    for files inside ``~/.autosorter/profiles/``, or the filename for custom
    ``--settings-file`` paths.
    """
    if settings_or_path is None:
        return "Default"

    raw_path: str | None
    if isinstance(settings_or_path, (str, os.PathLike)):
        raw_path = os.fspath(settings_or_path).strip()
    else:
        root = getattr(settings_or_path, "root_settings", settings_or_path)
        fp = getattr(root, "filepath", getattr(root, "_filepath", None))
        raw_path = os.fspath(fp).strip() if isinstance(fp, (str, os.PathLike)) else ""

    if not raw_path:
        return "Default"

    if app_dir is None:
        from app.config import _resolve_app_dir

        base_app_dir = _resolve_app_dir()
    else:
        base_app_dir = app_dir

    expanded = os.path.abspath(os.path.expanduser(raw_path))
    candidate = os.path.normcase(os.path.realpath(expanded))
    default_path = os.path.normcase(
        os.path.realpath(os.path.abspath(str(base_app_dir / "settings.json")))
    )
    if candidate == default_path:
        return "Default"

    profiles_dir = os.path.normcase(
        os.path.realpath(os.path.abspath(str(base_app_dir / "profiles")))
    )
    basename = os.path.basename(expanded)
    if os.path.dirname(candidate) == profiles_dir and basename.lower().endswith(
        ".json"
    ):
        stem = basename[:-5].strip()
        if stem:
            return stem

    return basename or "Custom"


def resolve_cli_settings_filepath(
    settings_file: str | None = None,
    profile: str | None = None,
    app_dir: Path | None = None,
) -> str | None:
    """Resolve an explicit ``--settings-file`` or ``--profile`` CLI argument to a file path."""
    sf_clean = str(settings_file).strip() if settings_file is not None else ""
    prof_clean = str(profile).strip() if profile is not None else ""

    if sf_clean and prof_clean:
        raise ValueError(
            "Cannot specify both --settings-file and --profile at the same time."
        )
    if sf_clean:
        if "\x00" in sf_clean:
            raise ValueError("Settings file path cannot contain null bytes.")
        resolved_sf = os.path.abspath(os.path.expanduser(sf_clean))
        if os.path.exists(resolved_sf) and os.path.isdir(resolved_sf):
            raise ValueError(
                f"Settings file path '{settings_file}' points to an existing directory."
            )
        return resolved_sf
    if prof_clean:
        return str(resolve_profile_settings_path(prof_clean, app_dir=app_dir))
    return None


def validate_cli_profile_exists(
    profile_name: str,
    resolved_path: str,
    *,
    create_profile: bool = False,
    app_dir: Path | None = None,
) -> None:
    """Validate that a CLI ``--profile`` JSON file exists unless ``--create-profile`` is passed.

    Raises ``ValueError`` with close-match suggestions when the target profile file
    does not exist, preventing accidental phantom JSON creation on typos.
    """
    if create_profile or os.path.isfile(resolved_path):
        return

    import difflib

    cleaned = str(profile_name).strip()
    stem = cleaned[:-5].strip() if cleaned.lower().endswith(".json") else cleaned
    available = list_profile_names(app_dir=app_dir)
    matches = difflib.get_close_matches(stem, available, n=3, cutoff=0.5)

    msg = f"Configuration profile '{stem or cleaned}' does not exist ({resolved_path})."
    if matches:
        msg += f" Did you mean: {', '.join(matches)}?"
    elif available:
        msg += f" Available profiles: {', '.join(available)}."
    msg += (
        " Pass --create-profile to create it, or run 'sortify config --list-profiles'"
        " to inspect available profiles."
    )
    raise ValueError(msg)


def _policy_to_dict(pol: Any) -> dict[str, Any]:
    """Convert a policy dictionary or Pydantic object into a plain mutable dict."""
    if isinstance(pol, dict):
        return copy.deepcopy(pol)
    if hasattr(pol, "model_dump"):
        return dict(pol.model_dump())
    return dict(pol)


def _policy_identity_key(pol: Any) -> tuple[Any, ...]:
    """Build a canonical deduplication/override key for single and compound policies."""
    d = pol if isinstance(pol, dict) else _policy_to_dict(pol)
    p_type = str(d.get("type", "") or "").strip().lower()
    p_act = str(d.get("action", "") or "").strip().lower()
    p_mode = str(d.get("match_mode", "all") or "all").strip().lower()
    p_neg = bool(d.get("negate", False))
    p_regex = bool(d.get("regex", False))
    p_case = bool(d.get("case_sensitive", False))
    raw_conds = d.get("conditions")
    if isinstance(raw_conds, list) and raw_conds:
        cond_sig = tuple(
            sorted(
                canonicalize_condition_node(c, default_case=p_case)
                for c in raw_conds
                if isinstance(c, dict)
            )
        )
        return ("compound", p_type, p_act, p_mode, p_neg, cond_sig)
    raw_expr = str(d.get("expression", "") or "").strip()
    expr_sig = raw_expr if (p_case or p_regex) else raw_expr.lower()
    return ("single", p_type, p_act, p_mode, p_neg, p_regex, p_case, expr_sig)


def _policy_tombstone_key(pol: Any) -> str:
    """Serialize ``_policy_identity_key(pol)`` into a deterministic JSON string tombstone."""
    return json.dumps(_policy_identity_key(pol), separators=(",", ":"))


def _normalize_tombstone_list(raw_items: Any) -> list[str]:
    """Validate and deduplicate a list of non-empty tombstone string keys."""
    if not isinstance(raw_items, (list, tuple, set)):
        raise ValueError("Folder scope tombstone entries must be a list of strings.")
    cleaned: set[str] = set()
    for item in raw_items:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(
                "Folder scope tombstone entries must be non-empty strings."
            )
        cleaned.add(item)
    return sorted(cleaned)


def resolve_closest_folder_scope(
    settings: Any,
    path: str | os.PathLike[str],
) -> str | None:
    """Find the deepest (closest) matching key in ``FOLDER_RULE_SCOPES`` for ``path``.

    Accepts either a file path or a directory path. Returns the canonicalized
    matching scope key from ``FOLDER_RULE_SCOPES``, or ``None`` if no scope
    contains ``path``.
    """
    if settings is None or path is None:
        return None
    root = getattr(settings, "root_settings", settings)
    raw_scopes = getattr(root, "FOLDER_RULE_SCOPES", None)
    if not isinstance(raw_scopes, dict) or not raw_scopes:
        return None

    try:
        raw_path = os.fspath(path).strip()
    except TypeError:
        return None
    if not raw_path:
        return None

    expanded = os.path.expanduser(raw_path)
    abs_path = os.path.abspath(expanded)
    target_dir = os.path.dirname(abs_path) if os.path.isfile(abs_path) else abs_path
    try:
        norm_target = normalize_folder_scope_key(target_dir)
    except ValueError:
        return None

    best_scope: str | None = None
    best_len = -1
    for raw_key, scope_val in raw_scopes.items():
        if not isinstance(scope_val, dict):
            continue
        try:
            norm_scope = normalize_folder_scope_key(str(raw_key))
        except ValueError:
            continue
        if norm_target == norm_scope:
            is_match = True
        else:
            try:
                is_match = os.path.commonpath([norm_target, norm_scope]) == norm_scope
            except ValueError:
                is_match = False
        if is_match and len(norm_scope) > best_len:
            best_scope = norm_scope
            best_len = len(norm_scope)
    return best_scope


def classify_rule_origin(
    settings: Any,
    kind: str,
    *,
    key: str | None = None,
    policy: Any | None = None,
) -> str:
    """Classify a rule's origin in ``settings`` as ``'global'``, ``'folder'``, or ``'override'``.

    Returns ``'global'`` when ``settings`` is not a :class:`ScopedSettingsView`.
    """
    if not isinstance(settings, ScopedSettingsView):
        return "global"
    return settings.get_rule_origin(kind, key=key, policy=policy)


class ScopedSettingsView:
    """Folder-scoped view over an :class:`AppSettings` (or ``Settings``) object.

    Reads and writes ``KEYWORD_RULES``, ``DISABLED_KEYWORD_RULES``,
    ``LEARNED_RULES``, ``DISABLED_LEARNED_RULES``, ``EXTENSION_CATEGORIES``,
    ``DISABLED_EXTENSION_CATEGORIES``, and ``POLICIES`` within
    ``FOLDER_RULE_SCOPES[scope_key]``, while delegating all
    other settings attributes and persistence methods to ``root_settings``.
    """

    _INTERNAL_ATTRS = frozenset(
        {
            "_root_settings",
            "_folder_path",
            "_scope_key",
            "_fallback_to_global",
            "_read_tables",
        }
    )

    def __init__(
        self,
        root_settings: Any,
        folder_path: str | os.PathLike[str],
        *,
        fallback_to_global: bool = True,
    ) -> None:
        unwrapped = getattr(root_settings, "root_settings", root_settings)
        object.__setattr__(self, "_root_settings", unwrapped)
        raw_path = os.fspath(folder_path).strip()
        object.__setattr__(self, "_folder_path", raw_path)
        object.__setattr__(self, "_scope_key", normalize_folder_scope_key(raw_path))
        object.__setattr__(self, "_fallback_to_global", bool(fallback_to_global))
        object.__setattr__(self, "_read_tables", set())

    @property
    def root_settings(self) -> Any:
        """Return the underlying root ``AppSettings`` instance."""
        return self._root_settings

    @property
    def folder_path(self) -> str:
        """Return the raw folder path string bound to this scoped view."""
        return self._folder_path

    @property
    def scope_key(self) -> str:
        """Return the canonicalized folder key used in ``FOLDER_RULE_SCOPES``."""
        return self._scope_key

    @property
    def fallback_to_global(self) -> bool:
        """Return whether global rule tables are included as baseline defaults."""
        return self._fallback_to_global

    @property
    def filepath(self) -> str | None:
        """Return the underlying configuration file path, if available."""
        return getattr(
            self._root_settings,
            "filepath",
            getattr(self._root_settings, "_filepath", None),
        )

    def for_folder(
        self,
        folder_path: str | os.PathLike[str] | None,
        *,
        fallback_to_global: bool = True,
    ) -> Any:
        """Resolve another folder scope against the underlying root settings."""
        if folder_path is None:
            return self._root_settings
        raw = os.fspath(folder_path).strip()
        if not raw:
            return self._root_settings
        return ScopedSettingsView(
            self._root_settings,
            raw,
            fallback_to_global=fallback_to_global,
        )

    def _get_raw_scope_entry(self) -> dict[str, Any]:
        raw_scopes = getattr(self._root_settings, "FOLDER_RULE_SCOPES", None)
        if not isinstance(raw_scopes, dict):
            return {}
        if self._scope_key in raw_scopes and isinstance(
            raw_scopes[self._scope_key], dict
        ):
            return raw_scopes[self._scope_key]
        for k, v in raw_scopes.items():
            if not isinstance(v, dict):
                continue
            try:
                if normalize_folder_scope_key(str(k)) == self._scope_key:
                    return v
            except ValueError:
                continue
        return {}

    def get_rule_origin(
        self,
        kind: str,
        *,
        key: str | None = None,
        policy: Any | None = None,
    ) -> str:
        """Return ``'global'``, ``'folder'``, or ``'override'`` for a rule in this scope."""
        scope_entry = self._get_raw_scope_entry()
        kind_low = str(kind or "").strip().lower()

        if kind_low == "policy":
            if policy is None:
                return "global"
            pol_id = _policy_identity_key(policy)
            in_local = any(
                _policy_identity_key(p) == pol_id
                for p in (scope_entry.get("POLICIES", []) or [])
                if isinstance(p, dict)
            )
            in_global = any(
                _policy_identity_key(p) == pol_id
                for p in (getattr(self._root_settings, "POLICIES", []) or [])
            )
            if in_local and in_global:
                return "override"
            if in_local:
                return "folder"
            return "global"

        table_pairs = {
            "keyword": ("KEYWORD_RULES", "DISABLED_KEYWORD_RULES"),
            "learned": ("LEARNED_RULES", "DISABLED_LEARNED_RULES"),
            "extension": ("EXTENSION_CATEGORIES", "DISABLED_EXTENSION_CATEGORIES"),
        }
        pair = table_pairs.get(kind_low)
        if pair is None or key is None:
            return "global"
        act_key, dis_key = pair
        in_local = key in (scope_entry.get(act_key, {}) or {}) or key in (
            scope_entry.get(dis_key, {}) or {}
        )
        in_global = key in (getattr(self._root_settings, act_key, {}) or {}) or key in (
            getattr(self._root_settings, dis_key, {}) or {}
        )
        if in_local and in_global:
            return "override"
        if in_local:
            return "folder"
        return "global"

    def _merge_active_disabled_table(
        self,
        scope_entry: dict[str, Any],
        *,
        name: str,
        active_key: str,
        disabled_key: str,
        tombstone_key: str,
    ) -> dict[str, Any]:
        """Merge global and folder-scoped active/disabled rule tables, honoring tombstones."""
        g_act = dict(getattr(self._root_settings, active_key, {}) or {})
        g_dis = dict(getattr(self._root_settings, disabled_key, {}) or {})
        s_act = dict(scope_entry.get(active_key, {}) or {})
        s_dis = dict(scope_entry.get(disabled_key, {}) or {})
        tombstones = set(scope_entry.get(tombstone_key, []) or [])
        for t_key in tombstones:
            g_act.pop(t_key, None)
            g_dis.pop(t_key, None)
        if name == active_key:
            for k in s_dis:
                g_act.pop(k, None)
            g_act.update(s_act)
            return g_act
        for k in s_act:
            g_dis.pop(k, None)
        g_dis.update(s_dis)
        return g_dis

    def _read_scoped_rule_table(self, name: str) -> Any:
        self._read_tables.add(name)
        scope_entry = self._get_raw_scope_entry()
        if name in FOLDER_SCOPE_TOMBSTONE_KEYS:
            return list(scope_entry.get(name, []) or [])

        if not self._fallback_to_global:
            if name == "POLICIES":
                return [
                    _policy_to_dict(p) for p in (scope_entry.get("POLICIES", []) or [])
                ]
            return copy.deepcopy(dict(scope_entry.get(name, {}) or {}))

        if name in _PAIRED_RULE_TABLES:
            active_key, disabled_key, tombstone_key = _PAIRED_RULE_TABLES[name]
            merged = self._merge_active_disabled_table(
                scope_entry,
                name=name,
                active_key=active_key,
                disabled_key=disabled_key,
                tombstone_key=tombstone_key,
            )
            if active_key == "EXTENSION_CATEGORIES":
                return copy.deepcopy(merged)
            return merged

        # POLICIES
        g_pols = [
            _policy_to_dict(p)
            for p in (getattr(self._root_settings, "POLICIES", []) or [])
        ]
        s_pols = [_policy_to_dict(p) for p in (scope_entry.get("POLICIES", []) or [])]
        pol_tombstones = set(scope_entry.get("DELETED_POLICIES", []) or [])
        scoped_identities = {_policy_identity_key(p) for p in s_pols}
        merged_pols = [
            p
            for p in g_pols
            if _policy_identity_key(p) not in scoped_identities
            and _policy_tombstone_key(p) not in pol_tombstones
        ]
        merged_pols.extend(s_pols)
        return merged_pols

    def _write_scoped_rule_table(
        self, name: str, value: Any, *, persist: bool = True
    ) -> None:
        raw_scopes = getattr(self._root_settings, "FOLDER_RULE_SCOPES", None)
        all_scopes: dict[str, dict[str, Any]] = {}
        if isinstance(raw_scopes, dict):
            for k, v in raw_scopes.items():
                if isinstance(v, dict):
                    try:
                        nk = normalize_folder_scope_key(str(k))
                    except ValueError:
                        nk = str(k)
                    all_scopes[nk] = copy.deepcopy(v)

        curr_scope = dict(all_scopes.get(self._scope_key, {}) or {})

        if name in FOLDER_SCOPE_TOMBSTONE_KEYS:
            cleaned_tombs = _normalize_tombstone_list(value)
            if cleaned_tombs:
                curr_scope[name] = cleaned_tombs
            else:
                curr_scope.pop(name, None)
        elif name == "POLICIES":
            if not isinstance(value, list):
                raise ValueError("POLICIES must be a list.")
            incoming_pols = [_policy_to_dict(p) for p in value]
            pol_tombstones = set(curr_scope.get("DELETED_POLICIES", []) or [])
            incoming_tomb_keys = {_policy_tombstone_key(p) for p in incoming_pols}
            # Re-adding a previously suppressed policy clears its tombstone
            pol_tombstones.difference_update(incoming_tomb_keys)

            if self._fallback_to_global:
                g_pols = [
                    _policy_to_dict(p)
                    for p in (getattr(self._root_settings, "POLICIES", []) or [])
                ]
                prev_scoped_ids = {
                    _policy_identity_key(p)
                    for p in (curr_scope.get("POLICIES", []) or [])
                }
                g_by_id = {_policy_identity_key(p): p for p in g_pols}
                g_tomb_keys = {_policy_tombstone_key(p) for p in g_pols}
                # Any global policy absent from a read-modify-write list becomes tombstoned
                if name in self._read_tables:
                    for g_tk in g_tomb_keys:
                        if g_tk not in incoming_tomb_keys:
                            pol_tombstones.add(g_tk)

                filtered_pols = [
                    p
                    for p in incoming_pols
                    if _policy_identity_key(p) in prev_scoped_ids
                    or g_by_id.get(_policy_identity_key(p)) != p
                ]
                if filtered_pols:
                    curr_scope["POLICIES"] = filtered_pols
                else:
                    curr_scope.pop("POLICIES", None)
            else:
                if incoming_pols:
                    curr_scope["POLICIES"] = incoming_pols
                else:
                    curr_scope.pop("POLICIES", None)

            if pol_tombstones:
                curr_scope["DELETED_POLICIES"] = sorted(pol_tombstones)
            else:
                curr_scope.pop("DELETED_POLICIES", None)
        else:
            if not isinstance(value, dict):
                raise ValueError(f"{name} must be a dictionary.")
            incoming_map = copy.deepcopy(dict(value))
            active_key, disabled_key, tombstone_key = _PAIRED_RULE_TABLES[name]
            other_name = disabled_key if name == active_key else active_key
            tombstones = set(curr_scope.get(tombstone_key, []) or [])

            # Re-adding or re-enabling any key clears its tombstone
            tombstones.difference_update(incoming_map.keys())

            if self._fallback_to_global:
                prev_effective_map = self._merge_active_disabled_table(
                    curr_scope,
                    name=name,
                    active_key=active_key,
                    disabled_key=disabled_key,
                    tombstone_key=tombstone_key,
                )
                global_act = dict(getattr(self._root_settings, active_key, {}) or {})
                global_dis = dict(getattr(self._root_settings, disabled_key, {}) or {})
                global_all_keys = set(global_act.keys()) | set(global_dis.keys())
                global_map = global_act if name == active_key else global_dis

                # Moving a key into this table clears any stale local entry in the counterpart table
                local_other = dict(curr_scope.get(other_name, {}) or {})
                for k in incoming_map:
                    local_other.pop(k, None)
                if local_other:
                    curr_scope[other_name] = local_other
                else:
                    curr_scope.pop(other_name, None)

                # Record tombstones for inherited global keys removed during a read-modify-write
                # and not present in the local counterpart table
                if name in self._read_tables:
                    for k in prev_effective_map:
                        if (
                            k not in incoming_map
                            and k in global_all_keys
                            and k not in local_other
                        ):
                            tombstones.add(k)

                prev_scoped_map = dict(curr_scope.get(name, {}) or {})
                filtered_map = {
                    k: v
                    for k, v in incoming_map.items()
                    if k in prev_scoped_map or global_map.get(k) != v
                }
                if filtered_map:
                    curr_scope[name] = filtered_map
                else:
                    curr_scope.pop(name, None)
            else:
                if incoming_map:
                    curr_scope[name] = incoming_map
                else:
                    curr_scope.pop(name, None)

            if tombstones:
                curr_scope[tombstone_key] = sorted(tombstones)
            else:
                curr_scope.pop(tombstone_key, None)

        if curr_scope:
            all_scopes[self._scope_key] = curr_scope
        else:
            all_scopes.pop(self._scope_key, None)

        if not persist:
            override_fn = getattr(self._root_settings, "override", None)
            if callable(override_fn):
                override_fn("FOLDER_RULE_SCOPES", all_scopes)
                return

        setattr(self._root_settings, "FOLDER_RULE_SCOPES", all_scopes)

    def override(self, name: str, value: Any) -> None:
        """Apply a scoped or root setting value in memory without persisting it."""
        if name in FOLDER_SCOPE_RULE_KEYS:
            self._write_scoped_rule_table(name, value, persist=False)
            return
        override_fn = getattr(self._root_settings, "override", None)
        if callable(override_fn):
            override_fn(name, value)
            return
        setattr(self._root_settings, name, value)

    def __getattr__(self, name: str) -> Any:
        """Delegate rule table reads to the folder scope and other attributes to root settings."""
        if name in FOLDER_SCOPE_RULE_KEYS:
            return self._read_scoped_rule_table(name)
        return getattr(self._root_settings, name)

    def __setattr__(self, name: str, value: Any) -> None:
        """Persist rule table assignments into the folder scope and delegate other attributes."""
        if name in self._INTERNAL_ATTRS:
            object.__setattr__(self, name, value)
            return
        if name in FOLDER_SCOPE_RULE_KEYS:
            self._write_scoped_rule_table(name, value)
            return
        setattr(self._root_settings, name, value)


def resolve_scoped_settings(
    settings: Any,
    folder_path: str | os.PathLike[str] | None,
    *,
    fallback_to_global: bool = True,
) -> Any:
    """Resolve a folder-scoped settings view when ``settings`` supports scoping."""
    if settings is None or folder_path is None:
        return settings
    raw = os.fspath(folder_path).strip()
    if not raw:
        return settings
    if callable(getattr(type(settings), "for_folder", None)):
        return settings.for_folder(raw, fallback_to_global=fallback_to_global)
    if isinstance(getattr(settings, "FOLDER_RULE_SCOPES", None), dict):
        return ScopedSettingsView(
            settings,
            raw,
            fallback_to_global=fallback_to_global,
        )
    return settings
