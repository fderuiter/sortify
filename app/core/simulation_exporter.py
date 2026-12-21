"""Simulation Exporter for dry-run reports in JSON and HTML formats."""

import contextlib
import html
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.accessible_html import (
    AccessibleHtmlBuilder,
    render_accessible_input,
    render_accessible_select,
    render_table,
    render_warning_banner,
)
from app.core.domain_contracts import _get_val, _make_json_serializable
from app.core.path_utils import scrub_pii_from_filename, scrub_user_home_paths
from app.core.plan_format import (
    compute_simulation_safety_status,
    normalize_conflict_policy,
)
from app.core.sensitivity_evaluator import SENSITIVITY_TIER_RANK, sensitivity_tier_rank
from app.core.text_utils import (
    _PII_CANDIDATE_RE,
    _has_extended_phi_trigger,
    sanitize_secret_patterns,
    scrub_pii_and_phi,
)
from app.core.verifier import VerificationEngine


class SimulationExporter:
    """Engine to serialize sorting plans and dry-run simulation results into JSON and HTML reports."""

    def __init__(
        self,
        plan: Any,
        base_dir: str = "",
        simulation_results: dict[str, Any] | None = None,
        conflict_policy: str = "skip",
    ):
        self.plan = plan
        self.base_dir = os.path.normpath(base_dir) if base_dir else ""
        self.conflict_policy = normalize_conflict_policy(conflict_policy)
        if simulation_results is not None:
            self.simulation_results = simulation_results
        else:
            self.simulation_results = VerificationEngine.verify_plan_integrity(
                self.base_dir, self.plan, conflict_policy=self.conflict_policy
            )

        self._cached_report_data: dict[str, Any] | None = None
        self._scrub_cache: dict[str, str] = {}

        # Build compiled regex for user home paths and secret triggers
        home_dirs = []
        # Path.home() raises RuntimeError when no home directory can be found.
        with contextlib.suppress(RuntimeError, KeyError, OSError):
            ph = str(Path.home())
            if ph and len(ph.strip("\\/ ")) > 2:
                home_dirs.append(ph)
        with contextlib.suppress(RuntimeError, KeyError, OSError):
            eu = os.path.expanduser("~")
            if eu and len(eu.strip("\\/ ")) > 2 and eu not in home_dirs:
                home_dirs.append(eu)
        for env_var in ("USERPROFILE", "HOME", "HOMEPATH"):
            val = os.environ.get(env_var)
            if val and len(val.strip("\\/ ")) > 2 and val not in home_dirs:
                home_dirs.append(val)
        self._home_dir_strs = home_dirs

        if self._home_dir_strs:
            sorted_homes = sorted(self._home_dir_strs, key=len, reverse=True)
            pattern = "|".join(re.escape(h) for h in sorted_homes)
            self._home_re: re.Pattern | None = re.compile(pattern, re.IGNORECASE)
        else:
            self._home_re = None

        self._secret_trigger_re: re.Pattern = re.compile(
            r"enc:|password|passwd|secret|api_key|apikey|access_token|auth_token|sk_|gh|AKIA|ASIA|Bearer|eyJ|BEGIN|KEY",
            re.IGNORECASE,
        )
        self._sensitive_target_masks: dict[str, str] = (
            self._collect_sensitive_target_masks(self.plan)
        )
        if self._sensitive_target_masks:
            sorted_raws = sorted(
                self._sensitive_target_masks.keys(), key=len, reverse=True
            )
            self._sensitive_target_re: re.Pattern | None = re.compile(
                "|".join(re.escape(r) for r in sorted_raws)
            )
        else:
            self._sensitive_target_re = None

    @classmethod
    def _collect_sensitive_target_masks(cls, plan_obj: Any) -> dict[str, str]:
        """Collect raw->masked target_filename pairs for held, quarantined, or redacted nodes."""
        masks: dict[str, str] = {}

        def _walk(node: Any) -> None:
            curr = (
                node.plan
                if hasattr(node, "plan") and isinstance(node.plan, dict)
                else node
            )
            if not isinstance(curr, dict):
                return
            for k, content in curr.items():
                if str(k).startswith("__"):
                    continue
                node_type = _get_val(content, "node_type") or _get_val(
                    content, "__type__"
                )
                is_file = (
                    content is None
                    or node_type == "file"
                    or (
                        isinstance(content, dict)
                        and node_type != "directory"
                        and (
                            "filepath" in content
                            or "source_path" in content
                            or "relative_source" in content
                            or "target_filename" in content
                            or "sensitivity_rating" in content
                            or "routed_by" in content
                        )
                    )
                )
                if is_file and content is not None:
                    pa = (
                        str(_get_val(content, "policy_action", "") or "")
                        .strip()
                        .lower()
                    )
                    rating = (
                        str(_get_val(content, "sensitivity_rating", "LOW") or "LOW")
                        .strip()
                        .upper()
                    )
                    if (
                        pa in ("sensitivity_hold", "quarantine", "redact")
                        or sensitivity_tier_rank(rating)
                        >= SENSITIVITY_TIER_RANK["HIGH"]
                        or rating == "UNVERIFIED"
                    ):
                        raw_tf = _get_val(content, "target_filename")
                        if raw_tf:
                            raw_tf_base = (
                                str(raw_tf).rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
                            )
                            clean_key = (
                                str(k).split("::", 1)[1] if "::" in str(k) else str(k)
                            )
                            orig_base = clean_key.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
                            masked = cls._mask_sensitive_filename(orig_base)
                            if raw_tf_base and raw_tf_base != masked:
                                masks[raw_tf_base] = masked
                elif isinstance(content, dict) and node_type != "file":
                    _walk(content)

        _walk(plan_obj)
        return masks

    @staticmethod
    def _mask_sensitive_filename(raw_name: str) -> str:
        """Return a PII-scrubbed basename for held, quarantined, or redacted items."""
        base = os.path.basename(str(raw_name or ""))
        _stem, ext = os.path.splitext(base)
        scrubbed = scrub_pii_from_filename(base).strip(" ._")
        if (
            not scrubbed
            or (ext and scrubbed.lower() == ext.lower())
            or scrubbed.startswith(".")
        ):
            return f"redacted_file{ext}" if ext else "redacted_file"
        return scrubbed

    @staticmethod
    def _is_sensitive_node(node: dict[str, Any]) -> bool:
        """Return True when a serialized plan leaf represents a held, redacted, or HIGH+ sensitivity item."""
        pa = str(node.get("policy_action") or "").strip().lower()
        if pa in ("sensitivity_hold", "quarantine", "redact"):
            return True
        rating = str(node.get("sensitivity_rating") or "").strip().upper()
        return (
            sensitivity_tier_rank(rating) >= SENSITIVITY_TIER_RANK["HIGH"]
            or rating == "UNVERIFIED"
        )

    def _scrub(self, text: str | None) -> str:
        """Scrub user home paths, sensitive credentials, and PII/PHI from text string with fast-path optimization."""
        if not text or not isinstance(text, str):
            return "" if text is None else str(text)

        if len(text) <= 2:
            return text

        cached = self._scrub_cache.get(text)
        if cached is not None:
            return cached

        orig_text = text
        if self._sensitive_target_re is not None:
            text = self._sensitive_target_re.sub(
                lambda m: self._sensitive_target_masks.get(m.group(0), m.group(0)),
                text,
            )

        if self._home_re and self._home_re.search(text):
            text = scrub_user_home_paths(text)

        if self._secret_trigger_re.search(text):
            text = sanitize_secret_patterns(text)

        if _PII_CANDIDATE_RE.search(text) is not None:
            text = scrub_pii_from_filename(text)

        if _has_extended_phi_trigger(text):
            text = scrub_pii_and_phi(text, replacement="[REDACTED]")

        self._scrub_cache[orig_text] = text
        return text

    def _scrub_structure(self, data: Any, key_name: str = "") -> Any:
        """Recursively scrub strings inside dictionary and list structures."""
        if isinstance(data, str):
            return self._scrub(data)
        elif isinstance(data, dict):
            node_type = data.get("node_type") or data.get("__type__")
            is_file_leaf = node_type == "file" or (
                node_type != "directory"
                and any(
                    field in data
                    for field in (
                        "filepath",
                        "source_path",
                        "relative_source",
                        "target_filename",
                        "sensitivity_rating",
                        "policy_action",
                    )
                )
            )
            if is_file_leaf and self._is_sensitive_node(data):
                orig_ref = str(
                    data.get("source_path")
                    or data.get("relative_source")
                    or data.get("filepath")
                    or key_name
                    or ""
                )
                sanitized_leaf: dict[str, Any] = {}
                for k, v in data.items():
                    if k == "keywords":
                        continue
                    out_k = (
                        self._scrub(k)
                        if isinstance(k, str) and ("/" in k or "\\" in k or "_" in k)
                        else k
                    )
                    if k == "target_filename" and v is not None:
                        sanitized_leaf[out_k] = self._scrub(
                            self._mask_sensitive_filename(orig_ref or str(v))
                        )
                    else:
                        sanitized_leaf[out_k] = self._scrub_structure(v)
                return sanitized_leaf
            return {
                (
                    self._scrub(k)
                    if isinstance(k, str) and ("/" in k or "\\" in k or "_" in k)
                    else k
                ): self._scrub_structure(v, key_name=str(k))
                for k, v in data.items()
            }
        elif isinstance(data, (list, tuple)):
            return [self._scrub_structure(item) for item in data]
        return data

    def _extract_move_mappings(self) -> list[dict[str, Any]]:
        """Extract flat move mappings with metadata, sensitivity ratings, collision flags, and confirmation status."""
        moves: list[dict[str, Any]] = []

        raw_plan = (
            self.plan.plan
            if hasattr(self.plan, "plan") and isinstance(self.plan.plan, dict)
            else self.plan
        )

        collision_paths = set()
        for col in list(self.simulation_results.get("collisions", [])) + list(
            self.simulation_results.get("recoverable_collisions", [])
        ):
            if col.get("path"):
                collision_paths.add(os.path.normpath(str(col["path"])))
            if col.get("source"):
                collision_paths.add(os.path.normpath(str(col["source"])))
            for extra_src in col.get("sources") or []:
                if extra_src:
                    collision_paths.add(os.path.normpath(str(extra_src)))

        circular_paths = set()
        for circ in self.simulation_results.get("circular_renames", []):
            if "path" in circ:
                circular_paths.add(os.path.normpath(circ["path"]))

        def _traverse(node: Any, current_dest: str = ""):
            curr_dict = (
                node.plan
                if hasattr(node, "plan") and isinstance(node.plan, dict)
                else node
            )
            if not isinstance(curr_dict, dict):
                return

            for key, content in curr_dict.items():
                if str(key).startswith("__"):
                    continue
                node_type = _get_val(content, "node_type") or _get_val(
                    content, "__type__"
                )
                is_file = (
                    content is None
                    or node_type == "file"
                    or (
                        isinstance(content, dict)
                        and node_type != "directory"
                        and (
                            "filepath" in content
                            or "source_path" in content
                            or "relative_source" in content
                            or "target_filename" in content
                            or "sensitivity_rating" in content
                            or "routed_by" in content
                        )
                    )
                )

                if is_file:
                    src_root_val = str(
                        _get_val(content, "source_root") or self.base_dir or ""
                    )
                    raw_sp = _get_val(content, "source_path") or _get_val(
                        content, "filepath"
                    )
                    if raw_sp:
                        sp_str = str(raw_sp)
                        if "::" in sp_str:
                            root_part, rel_part = sp_str.split("::", 1)
                            eff_root = src_root_val or root_part
                            sp_str = rel_part
                        else:
                            eff_root = src_root_val
                        if os.path.isabs(sp_str):
                            source_path = os.path.normpath(sp_str)
                        elif eff_root:
                            source_path = os.path.normpath(
                                os.path.join(eff_root, sp_str)
                            )
                        else:
                            source_path = os.path.normpath(sp_str)
                    else:
                        raw_rel = str(_get_val(content, "relative_source") or key)
                        if "::" in raw_rel:
                            root_part, rel_src = raw_rel.split("::", 1)
                            eff_root = src_root_val or root_part
                        else:
                            rel_src = raw_rel
                            eff_root = src_root_val
                        if os.path.isabs(rel_src):
                            source_path = os.path.normpath(rel_src)
                        elif (
                            (rel_src.startswith(("../", "..\\")) or rel_src == "..")
                            and current_dest
                            and not os.path.isabs(current_dest)
                        ):
                            base_with_dest = (
                                os.path.join(eff_root, current_dest)
                                if eff_root
                                else current_dest
                            )
                            source_path = os.path.normpath(
                                os.path.join(base_with_dest, rel_src)
                            )
                        elif eff_root:
                            source_path = os.path.normpath(
                                os.path.join(eff_root, rel_src)
                            )
                        else:
                            source_path = os.path.normpath(rel_src)

                    clean_key = (
                        str(key).split("::", 1)[1] if "::" in str(key) else str(key)
                    )
                    sens_rating = str(
                        _get_val(content, "sensitivity_rating", "LOW") or "LOW"
                    ).upper()
                    sens_score = float(
                        _get_val(content, "sensitivity_score", 0.0) or 0.0
                    )

                    policy_action_raw = str(
                        _get_val(content, "policy_action", "") or ""
                    ).strip()
                    policy_action = policy_action_raw.lower()

                    is_quarantine_hold = (
                        sensitivity_tier_rank(sens_rating)
                        >= SENSITIVITY_TIER_RANK["HIGH"]
                        or sens_rating == "UNVERIFIED"
                        or policy_action in ("sensitivity_hold", "quarantine")
                    )

                    if is_quarantine_hold or policy_action == "redact":
                        orig_base = clean_key.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
                        target_fn = self._mask_sensitive_filename(orig_base)
                    else:
                        raw_tf = str(_get_val(content, "target_filename") or clean_key)
                        target_fn = scrub_pii_from_filename(
                            raw_tf.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
                        )

                    dest_override = _get_val(content, "destination_override")
                    if dest_override:
                        do_str = str(dest_override)
                        dest_dir = (
                            os.path.normpath(do_str)
                            if os.path.isabs(do_str) or not self.base_dir
                            else os.path.normpath(os.path.join(self.base_dir, do_str))
                        )
                    elif current_dest:
                        dest_dir = (
                            os.path.normpath(os.path.join(self.base_dir, current_dest))
                            if self.base_dir and not os.path.isabs(current_dest)
                            else os.path.normpath(current_dest)
                        )
                    else:
                        dest_dir = self.base_dir

                    target_path = (
                        os.path.normpath(os.path.join(dest_dir, target_fn))
                        if dest_dir
                        else target_fn
                    )

                    dup_action = (
                        str(_get_val(content, "duplicate_action", "") or "")
                        .strip()
                        .lower()
                    )
                    is_duplicate = bool(_get_val(content, "is_duplicate"))
                    is_excl = bool(
                        _get_val(content, "is_excluded")
                        or _get_val(content, "excluded")
                        or _get_val(content, "is_checked") is False
                    )

                    routed_by_raw = str(
                        _get_val(content, "routed_by", "") or ""
                    ).strip()
                    raw_match = _get_val(content, "match")
                    if raw_match is None:
                        raw_match = _get_val(content, "keyword")
                    match_raw = str(raw_match).strip() if raw_match is not None else ""

                    status_val = str(_get_val(content, "status", "") or "")
                    is_confirmed = bool(
                        _get_val(content, "confirmed")
                        or _get_val(content, "is_confirmed")
                        or _get_val(content, "user_confirmed")
                        or status_val in ("Confirmed", "Locked")
                    )

                    has_collision = (
                        source_path in collision_paths
                        or target_path in collision_paths
                        or source_path in circular_paths
                        or target_path in circular_paths
                    )

                    if (is_excl and (dup_action == "skip" or is_duplicate)) or (
                        dup_action == "skip"
                    ):
                        mapping_status = "DUPLICATE_SKIPPED"
                    elif policy_action == "trash" and not is_duplicate:
                        mapping_status = "POLICY_TRASH"
                    elif dup_action == "trash" or (
                        policy_action == "trash" and is_duplicate
                    ):
                        mapping_status = "DUPLICATE_TRASH"
                    elif dup_action == "stage":
                        mapping_status = "DUPLICATE_STAGED"
                    elif is_quarantine_hold:
                        mapping_status = "QUARANTINED"
                    elif has_collision:
                        mapping_status = "COLLISION"
                    else:
                        mapping_status = "PLANNED"

                    moves.append(
                        {
                            "source_path": self._scrub(source_path),
                            "target_path": self._scrub(target_path),
                            "target_filename": self._scrub(target_fn),
                            "routed_by": (
                                self._scrub(routed_by_raw) if routed_by_raw else None
                            ),
                            "match": self._scrub(match_raw) if match_raw else None,
                            "policy_action": (
                                self._scrub(policy_action_raw)
                                if policy_action_raw
                                else None
                            ),
                            "sensitivity_rating": sens_rating,
                            "sensitivity_score": sens_score,
                            "collision_flag": has_collision,
                            "confirmation_status": "Confirmed"
                            if is_confirmed
                            else "Unconfirmed",
                            "quarantine_hold": is_quarantine_hold,
                            "status": mapping_status,
                        }
                    )
                elif isinstance(content, dict) and node_type != "file":
                    next_dest = (
                        str(key)
                        if not current_dest or os.path.isabs(str(key))
                        else os.path.join(current_dest, str(key))
                    )
                    _traverse(content, next_dest)

        _traverse(raw_plan)
        return moves

    def generate_report_data(self) -> dict[str, Any]:
        """Generate structured simulation report dictionary with caching."""
        if self._cached_report_data is not None:
            return self._cached_report_data

        serializable_plan = _make_json_serializable(self.plan)
        scrubbed_plan = self._scrub_structure(serializable_plan)

        move_mappings = self._extract_move_mappings()

        raw_combined_collisions: list[dict[str, Any]] = []
        seen_col_keys: set[tuple[Any, ...]] = set()
        for col in list(self.simulation_results.get("collisions", [])) + list(
            self.simulation_results.get("recoverable_collisions", [])
        ):
            dedup_k = (
                col.get("type"),
                col.get("path"),
                col.get("source"),
                tuple(col.get("sources") or ()),
            )
            if dedup_k not in seen_col_keys:
                seen_col_keys.add(dedup_k)
                raw_combined_collisions.append(col)

        collisions = self._scrub_structure(raw_combined_collisions)
        circular_renames = self._scrub_structure(
            self.simulation_results.get("circular_renames", [])
        )
        broken_links = self._scrub_structure(
            self.simulation_results.get("broken_links", [])
        )
        long_paths = self._scrub_structure(
            self.simulation_results.get("long_paths", [])
        )
        invalid_renames = self._scrub_structure(
            self.simulation_results.get("invalid_renames", [])
        )
        unconfirmed_renames = self._scrub_structure(
            self.simulation_results.get("unconfirmed_renames", [])
        )

        all_warnings = self._scrub_structure(
            self.simulation_results.get("warnings", [])
        )

        sensitivity_holds_count = sum(
            1 for m in move_mappings if m.get("quarantine_hold")
        )
        unconfirmed_count = sum(
            1 for m in move_mappings if m.get("confirmation_status") == "Unconfirmed"
        )

        success = self.simulation_results.get("success", False)
        safety_status = compute_simulation_safety_status(
            self.simulation_results,
            conflict_policy=self.conflict_policy,
            sensitivity_holds_count=sensitivity_holds_count,
        )

        now_str = datetime.now(UTC).isoformat()

        res = {
            "title": "Sortify Dry-Run Simulation Report",
            "generated_at": now_str,
            "base_directory": self._scrub(self.base_dir),
            "conflict_policy": self.conflict_policy,
            "summary": {
                "total_files": len(move_mappings),
                "total_moves": len(move_mappings),
                "collisions_count": len(collisions),
                "circular_renames_count": len(circular_renames),
                "broken_links_count": len(broken_links),
                "long_paths_count": len(long_paths),
                "invalid_renames_count": len(invalid_renames),
                "unconfirmed_renames_count": unconfirmed_count,
                "sensitivity_holds_count": sensitivity_holds_count,
                "total_warnings": len(all_warnings),
                "conflict_policy": self.conflict_policy,
                "success": success,
                "safety_status": safety_status,
            },
            "simulation_warnings": all_warnings,
            "collisions": collisions,
            "circular_renames": circular_renames,
            "broken_links": broken_links,
            "long_paths": long_paths,
            "invalid_renames": invalid_renames,
            "unconfirmed_renames": unconfirmed_renames,
            "move_mappings": move_mappings,
            "plan_hierarchy": scrubbed_plan,
        }
        self._cached_report_data = res
        return res

    def export_json(self, output_path: str | Path | None = None) -> str:
        """Serialize simulation report into JSON format and write to output_path if specified."""
        data = self.generate_report_data()
        json_content = json.dumps(data, indent=2)

        if output_path is not None:
            p = Path(output_path)
            if p.parent and not p.parent.exists():
                p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json_content, encoding="utf-8")

        return json_content

    def export_html(self, output_path: str | Path | None = None) -> str:
        """Serialize simulation report into standalone HTML format and write to output_path if specified."""
        data = self.generate_report_data()
        summary = data["summary"]
        move_mappings = data["move_mappings"]
        warnings = data["simulation_warnings"]

        safety_status = summary["safety_status"]
        if safety_status == "PASSED_SAFETY_CHECK":
            badge_class = "status-passed"
            badge_text = "SAFE TO EXECUTE"
        elif safety_status == "WARNINGS_DETECTED":
            badge_class = "status-warning"
            badge_text = "WARNINGS DETECTED"
        else:
            badge_class = "status-danger"
            badge_text = "SAFETY HOLD"

        # Build warning banners
        warning_banner_html = render_warning_banner(
            warnings=warnings,
            heading_level=2,
        )

        # Build table rows with optimized row template
        row_template = (
            '<tr data-collision="{col}" data-hold="{hold}" data-confirmed="{conf}">'
            '<td class="code-cell">{src}</td>'
            '<td class="code-cell">{tgt}</td>'
            "<td>{fn}</td>"
            '<td><span class="badge {sens_cls}">{sens}</span>{hold_badge}</td>'
            "<td>{col_badge}</td>"
            "<td>{conf_badge}</td>"
            "</tr>"
        )

        badge_ok = '<span class="badge badge-success">OK</span>'
        badge_collision = '<span class="badge badge-danger">COLLISION</span>'
        badge_confirmed = '<span class="badge badge-info">Confirmed</span>'
        badge_unconfirmed = '<span class="badge badge-muted">Unconfirmed</span>'
        badge_quarantine_hold = (
            ' <span class="badge badge-danger">QUARANTINE HOLD</span>'
        )

        table_rows = []
        for m in move_mappings:
            sens = m["sensitivity_rating"]
            if sens in ("CRITICAL", "HIGH", "RESTRICTED", "QUARANTINE"):
                sens_badge_class = "badge-danger"
            elif sens == "MEDIUM":
                sens_badge_class = "badge-warning"
            else:
                sens_badge_class = "badge-success"

            is_col = m["collision_flag"]
            is_conf = m["confirmation_status"] == "Confirmed"
            is_hold = m.get("quarantine_hold", False)
            fn_escaped = html.escape(m["target_filename"], quote=True)
            routed_by_val = m.get("routed_by")
            match_val = m.get("match")
            status_val = m.get("status", "PLANNED")
            extra_fn_badges = ""
            if routed_by_val:
                rule_lbl = (
                    f'{routed_by_val} "{match_val}"'
                    if match_val and str(match_val).lower() != "none"
                    else str(routed_by_val)
                )
                extra_fn_badges += (
                    f' <span class="badge badge-info">RULE: '
                    f"{html.escape(rule_lbl, quote=True)}</span>"
                )
            if status_val in (
                "POLICY_TRASH",
                "DUPLICATE_TRASH",
                "DUPLICATE_STAGED",
                "DUPLICATE_SKIPPED",
            ):
                disp_cls = (
                    "badge-warning"
                    if status_val in ("POLICY_TRASH", "DUPLICATE_TRASH")
                    else "badge-muted"
                )
                extra_fn_badges += (
                    f' <span class="badge {disp_cls}">'
                    f"{html.escape(status_val, quote=True)}</span>"
                )

            table_rows.append(
                row_template.format(
                    col="true" if is_col else "false",
                    hold="true" if is_hold else "false",
                    conf="true" if is_conf else "false",
                    src=html.escape(m["source_path"], quote=True),
                    tgt=html.escape(m["target_path"], quote=True),
                    fn=f"{fn_escaped}{extra_fn_badges}",
                    sens_cls=sens_badge_class,
                    sens=html.escape(sens, quote=True),
                    hold_badge=badge_quarantine_hold if is_hold else "",
                    col_badge=badge_collision if is_col else badge_ok,
                    conf_badge=badge_confirmed if is_conf else badge_unconfirmed,
                )
            )

        table_rows_html = "".join(table_rows)
        data_base_dir = html.escape(data["base_directory"], quote=True)

        styles = """
        :root {
            --bg-color: #0d1117;
            --card-bg: #161b22;
            --border-color: #30363d;
            --text-color: #c9d1d9;
            --text-muted: #8b949e;
            --accent-blue: #58a6ff;
            --accent-green: #238636;
            --accent-warning: #d29922;
            --accent-danger: #da3633;
            --font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            --mono-font: SFMono-Regular, Consolas, "Liberation Mono", Menlo, monospace;
        }
        body {
            background-color: var(--bg-color);
            color: var(--text-color);
            font-family: var(--font-family);
            margin: 0;
            padding: 24px;
            line-height: 1.5;
        }
        .header-container {
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-bottom: 1px solid var(--border-color);
            padding-bottom: 16px;
            margin-bottom: 24px;
        }
        .header-title h1 {
            margin: 0 0 8px 0;
            font-size: 24px;
            color: #ffffff;
        }
        .header-meta {
            color: var(--text-muted);
            font-size: 14px;
        }
        .status-badge {
            padding: 8px 16px;
            border-radius: 20px;
            font-weight: bold;
            font-size: 14px;
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }
        .status-passed {
            background-color: rgba(35, 134, 54, 0.2);
            border: 1px solid var(--accent-green);
            color: #3fb950;
        }
        .status-warning {
            background-color: rgba(210, 153, 34, 0.2);
            border: 1px solid var(--accent-warning);
            color: #d29922;
        }
        .status-danger {
            background-color: rgba(218, 54, 51, 0.2);
            border: 1px solid var(--accent-danger);
            color: #f85149;
        }
        .metrics-grid {
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
            gap: 16px;
            margin-bottom: 24px;
        }
        .metric-card {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            padding: 16px;
        }
        .metric-value {
            font-size: 28px;
            font-weight: bold;
            color: #ffffff;
            margin-bottom: 4px;
        }
        .metric-label {
            color: var(--text-muted);
            font-size: 13px;
            text-transform: uppercase;
        }
        .warning-banner {
            background-color: rgba(210, 153, 34, 0.1);
            border: 1px solid var(--accent-warning);
            border-radius: 8px;
            padding: 16px;
            margin-bottom: 24px;
        }
        .warning-banner h2, .warning-banner h3 {
            margin: 0 0 12px 0;
            color: var(--accent-warning);
            font-size: 18px;
        }
        .warning-banner ul {
            margin: 0;
            padding-left: 20px;
        }
        .controls-row {
            display: flex;
            gap: 12px;
            margin-bottom: 16px;
            flex-wrap: wrap;
        }
        .search-input {
            flex: 1;
            min-width: 250px;
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            color: var(--text-color);
            padding: 8px 12px;
            border-radius: 6px;
            font-size: 14px;
        }
        .filter-select {
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            color: var(--text-color);
            padding: 8px 12px;
            border-radius: 6px;
            font-size: 14px;
        }
        .data-table {
            width: 100%;
            border-collapse: collapse;
            background-color: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 8px;
            overflow: hidden;
        }
        .data-table th, .data-table td {
            padding: 10px 14px;
            text-align: left;
            border-bottom: 1px solid var(--border-color);
            font-size: 13px;
        }
        .data-table th {
            background-color: #21262d;
            color: #ffffff;
            font-weight: 600;
        }
        .code-cell {
            font-family: var(--mono-font);
            font-size: 12px;
            word-break: break-all;
        }
        .badge {
            display: inline-block;
            padding: 2px 8px;
            border-radius: 12px;
            font-size: 11px;
            font-weight: 600;
        }
        .badge-success { background: rgba(35, 134, 54, 0.2); color: #3fb950; border: 1px solid var(--accent-green); }
        .badge-warning { background: rgba(210, 153, 34, 0.2); color: #d29922; border: 1px solid var(--accent-warning); }
        .badge-danger { background: rgba(218, 54, 51, 0.2); color: #f85149; border: 1px solid var(--accent-danger); }
        .badge-info { background: rgba(88, 166, 255, 0.2); color: #58a6ff; border: 1px solid var(--accent-blue); }
        .badge-muted { background: rgba(139, 148, 158, 0.2); color: var(--text-muted); border: 1px solid var(--text-muted); }
        """

        header_content = f"""        <div class="header-container">
            <div class="header-title">
                <h1>Sortify Dry-Run Simulation Report</h1>
                <div class="header-meta">
                    Generated: {data["generated_at"]} | Target Directory: <code>{data_base_dir}</code> | Conflict Policy: <code>{html.escape(summary["conflict_policy"], quote=True)}</code>
                </div>
            </div>
            <div>
                <span class="status-badge {badge_class}">{badge_text}</span>
            </div>
        </div>"""

        search_input_html = render_accessible_input(
            input_id="searchInput",
            label_text="Search paths, filenames, or sensitivity",
            input_type="text",
            placeholder="Search paths, filenames, or sensitivity...",
            input_class="search-input",
            aria_label="Search paths, filenames, or sensitivity",
        )
        filter_select_html = render_accessible_select(
            select_id="filterSelect",
            label_text="Filter file mappings",
            select_class="filter-select",
            aria_label="Filter file mappings",
            options=[
                ("all", "All File Mappings"),
                ("collisions", "Collisions Only"),
                ("holds", "Quarantine Holds Only"),
                ("confirmed", "Confirmed Only"),
                ("unconfirmed", "Unconfirmed Only"),
            ],
        )

        table_html = render_table(
            columns=[
                "Source Path",
                "Target Path",
                "Filename",
                "Sensitivity Rating",
                "Collision Flag",
                "Confirmation Status",
            ],
            rows_html=table_rows_html,
            table_id="mappingsTable",
            table_class="data-table",
        )

        main_content = f"""        <div class="metrics-grid">
            <div class="metric-card">
                <div class="metric-value">{summary["total_files"]}</div>
                <div class="metric-label">Total Files Analyzed</div>
            </div>
            <div class="metric-card">
                <div class="metric-value">{summary["collisions_count"]}</div>
                <div class="metric-label">Path Collisions</div>
            </div>
            <div class="metric-card">
                <div class="metric-value">{summary["sensitivity_holds_count"]}</div>
                <div class="metric-label">Sensitivity Quarantine Holds</div>
            </div>
            <div class="metric-card">
                <div class="metric-value">{summary["broken_links_count"]}</div>
                <div class="metric-label">Broken Symlinks / Links</div>
            </div>
            <div class="metric-card">
                <div class="metric-value">{summary["total_warnings"]}</div>
                <div class="metric-label">Total Warnings</div>
            </div>
        </div>

        {warning_banner_html}

        <div class="controls-row">
            {search_input_html}
            {filter_select_html}
        </div>

        {table_html}"""

        scripts = """
        document.addEventListener('DOMContentLoaded', function() {
            const searchInput = document.getElementById('searchInput');
            const filterSelect = document.getElementById('filterSelect');
            const tableRows = document.querySelectorAll('#mappingsTable tbody tr');

            function filterTable() {
                const query = searchInput.value.toLowerCase();
                const filterVal = filterSelect.value;

                tableRows.forEach(row => {
                    const text = row.textContent.toLowerCase();
                    const matchesSearch = text.includes(query);

                    const isCollision = row.getAttribute('data-collision') === 'true';
                    const isHold = row.getAttribute('data-hold') === 'true';
                    const isConfirmed = row.getAttribute('data-confirmed') === 'true';

                    let matchesFilter = true;
                    if (filterVal === 'collisions') matchesFilter = isCollision;
                    else if (filterVal === 'holds') matchesFilter = isHold;
                    else if (filterVal === 'confirmed') matchesFilter = isConfirmed;
                    else if (filterVal === 'unconfirmed') matchesFilter = !isConfirmed;

                    row.style.display = (matchesSearch && matchesFilter) ? '' : 'none';
                });
            }

            searchInput.addEventListener('input', filterTable);
            filterSelect.addEventListener('change', filterTable);
        });
        """

        builder = AccessibleHtmlBuilder(
            title="Sortify - Dry-Run Simulation Report",
            lang="en",
            styles=styles,
            scripts=scripts,
        )
        builder.set_header(header_content)
        builder.set_main(main_content)
        html_content = builder.render()

        if output_path is not None:
            p = Path(output_path)
            if p.parent and not p.parent.exists():
                p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(html_content, encoding="utf-8")

        return html_content
