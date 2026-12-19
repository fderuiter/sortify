"""The sort sessions recorded in the app store (ADR 0008)."""

import logging
import os
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any, Literal

logger = logging.getLogger(__name__)

# Minimum prefix length accepted when resolving truncated session IDs.
MIN_SESSION_PREFIX_LENGTH = 6

# Statuses of a session whose moves never finished.
UNFINISHED_STATUSES = ("active", "uncommitted", "failed")

# Statuses of a session eligible for user-requested undo when moves exist.
UNDOABLE_SESSION_STATUSES = (
    "completed",
    "partially_rolled_back",
    "cancelled",
    "active",
    "failed",
    "uncommitted",
)


@dataclass(frozen=True, slots=True)
class SessionResolution:
    """Outcome of resolving a full or prefix session identifier."""

    status: Literal["exact", "prefix", "ambiguous", "not_found"]
    query: str
    session: dict[str, Any] | None = None
    matches: tuple[dict[str, Any], ...] = ()


RollbackErrorKind = Literal[
    "none",
    "invalid_session",
    "hash_mismatch",
    "missing_target",
    "permission_error",
    "os_error",
    "unknown",
]


@dataclass(frozen=True, slots=True)
class RecoveryRollbackResult:
    """Structured outcome of rolling back an abandoned session."""

    ok: bool
    session_id: str | None = None
    error_kind: RollbackErrorKind = "none"
    message: str = ""
    restored_count: int = 0
    conflict_paths: tuple[str, ...] = ()
    missing_targets: tuple[str, ...] = ()
    rollback_completed: bool = False
    session_status: str = ""

    def __bool__(self) -> bool:
        """Return True when the recovery rollback succeeded."""
        return self.ok


def session_requires_conflict_review(session_info: dict[str, Any] | None) -> bool:
    """Return True when recovering ``session_info`` requires interactive conflict review."""
    if not session_info or not isinstance(session_info, dict):
        return False
    if session_info.get("recovery_kind") == "incomplete_undo":
        return True
    if int(session_info.get("conflict_count") or 0) > 0:
        return True
    return bool(session_info.get("conflict_paths"))


def _count(conn, table: str, session_id: str) -> int:
    try:
        row = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE session_id = ?", (session_id,)
        ).fetchone()
        return row[0] if row else 0
    except Exception:  # noqa: BLE001 - table may not exist in legacy database
        return 0


def list_sessions(store=None) -> list:
    """Return every session in the store, newest first.

    Each entry carries the session's id, timestamp, base folder, status,
    reversible ``step_count`` and ``file_count``, and ``trashed_count`` for
    duplicates handed off to native OS Trash.
    """
    from app.core.moves import session_summary_dicts
    from app.core.store import open_store

    store = store or open_store()
    store_path = str(store.path)
    return session_summary_dicts(store_path, history_db_path=store_path)


def resolve_session_id(
    session_id_query: str,
    sessions: Sequence[dict[str, Any]] | None = None,
    *,
    store: Any = None,
    min_prefix_length: int = MIN_SESSION_PREFIX_LENGTH,
) -> SessionResolution:
    """Resolve an exact ``session_id`` or unique case-insensitive prefix.

    Returns a :class:`SessionResolution` with ``status`` set to ``"exact"``,
    ``"prefix"``, ``"ambiguous"``, or ``"not_found"``.
    """
    query = (session_id_query or "").strip()
    if not query:
        return SessionResolution(status="not_found", query=query)

    catalog = list_sessions(store=store) if sessions is None else sessions
    query_lower = query.lower()

    ci_exact_matches: list[dict[str, Any]] = []
    for entry in catalog:
        sid = str(entry.get("session_id") or "").strip()
        if not sid:
            continue
        if sid == query:
            return SessionResolution(
                status="exact",
                query=query,
                session=entry,
                matches=(entry,),
            )
        if sid.lower() == query_lower:
            ci_exact_matches.append(entry)

    if len(ci_exact_matches) == 1:
        matched = ci_exact_matches[0]
        return SessionResolution(
            status="exact",
            query=query,
            session=matched,
            matches=(matched,),
        )
    if len(ci_exact_matches) > 1:
        return SessionResolution(
            status="ambiguous",
            query=query,
            session=None,
            matches=tuple(ci_exact_matches),
        )

    if len(query) < min_prefix_length:
        return SessionResolution(status="not_found", query=query)

    prefix_matches: list[dict[str, Any]] = [
        entry
        for entry in catalog
        if str(entry.get("session_id") or "").strip().lower().startswith(query_lower)
    ]
    if len(prefix_matches) == 1:
        matched = prefix_matches[0]
        return SessionResolution(
            status="prefix",
            query=query,
            session=matched,
            matches=(matched,),
        )
    if len(prefix_matches) > 1:
        return SessionResolution(
            status="ambiguous",
            query=query,
            session=None,
            matches=tuple(prefix_matches),
        )
    return SessionResolution(status="not_found", query=query)


def _session_has_moves_in_states(
    session_entry: dict[str, Any],
    states: tuple[str, ...],
    store: Any = None,
    *,
    catch_all_errors: bool = False,
) -> bool:
    """Probe SQLite (with legacy fallback) to check if ``session_entry`` has moves in ``states``."""
    sid = session_entry.get("session_id")
    if not sid:
        return False
    target_db_path = (
        str(store.path)
        if store is not None and getattr(store, "path", None)
        else session_entry.get("history_db_path")
    )
    if not (isinstance(target_db_path, str) and os.path.exists(target_db_path)):
        return True

    from app.core.db_conn import DB_ERRORS, get_db_connection
    from app.core.moves import _read_legacy_moves_for_session

    placeholders = ", ".join("?" for _ in states)
    caught: tuple[type[BaseException], ...] = (
        (Exception,)
        if catch_all_errors
        else (*DB_ERRORS, OSError, RuntimeError, ValueError)
    )
    try:
        conn = get_db_connection(target_db_path)
        row = conn.execute(
            f"SELECT 1 FROM moves WHERE session_id = ? AND state IN ({placeholders}) LIMIT 1",
            (str(sid), *states),
        ).fetchone()
        if row is not None:
            return True
        any_moves_row = conn.execute(
            "SELECT 1 FROM moves WHERE session_id = ? LIMIT 1",
            (str(sid),),
        ).fetchone()
        if any_moves_row is not None:
            return False
        legacy_moves = _read_legacy_moves_for_session(conn, str(sid))
        if legacy_moves:
            return any(m.state in states for m in legacy_moves)
        return False
    except caught:
        return True


def can_undo_session(session_entry: dict[str, Any] | None, store: Any = None) -> bool:
    """Return True only when ``session_entry`` has an undoable status and recorded moves."""
    if not session_entry or not isinstance(session_entry, dict):
        return False
    if not session_entry.get("session_id"):
        return False
    status = str(session_entry.get("status") or "").strip().lower()
    if status not in UNDOABLE_SESSION_STATUSES:
        return False
    if status == "completed" and int(session_entry.get("trashed_count") or 0) > 0:
        return True
    if int(session_entry.get("step_count") or 0) <= 0:
        return False
    if (
        "completed_move_count" in session_entry
        and session_entry.get("completed_move_count") is not None
    ):
        return True
    return _session_has_moves_in_states(
        session_entry,
        ("done", "verified", "intent"),
        store=store,
        catch_all_errors=False,
    )


def _has_files(folder: str) -> bool:
    return any(files for _root, _dirs, files in os.walk(folder))


def _batch_count_by_session(
    conn, table: str, session_ids: Sequence[str]
) -> dict[str, int]:
    from app.core.db_conn import DB_ERRORS
    from app.core.moves import _iter_chunks

    counts: dict[str, int] = {}
    for chunk in _iter_chunks(session_ids):
        placeholders = ", ".join("?" for _ in chunk)
        try:
            rows = conn.execute(
                f"SELECT session_id, COUNT(*) FROM {table} "
                f"WHERE session_id IN ({placeholders}) GROUP BY session_id",
                tuple(chunk),
            ).fetchall()
        except DB_ERRORS:
            return {}
        for sid, cnt in rows:
            counts[str(sid)] = int(cnt or 0)
    return counts


def _batch_step_counts_with_legacy_fallback(
    conn, session_ids: Sequence[str]
) -> dict[str, int]:
    unique_sids = list(dict.fromkeys(str(sid) for sid in session_ids if sid))
    counts: dict[str, int] = dict.fromkeys(unique_sids, 0)
    if not unique_sids:
        return counts

    move_counts = _batch_count_by_session(conn, "moves", unique_sids)
    for sid, cnt in move_counts.items():
        if cnt:
            counts[sid] = cnt

    missing = [sid for sid in unique_sids if not counts[sid]]
    if missing:
        step_counts = _batch_count_by_session(conn, "step_ledger", missing)
        for sid, cnt in step_counts.items():
            if cnt:
                counts[sid] = cnt

    missing = [sid for sid in missing if not counts[sid]]
    if missing:
        tx_counts = _batch_count_by_session(conn, "transaction_ledger", missing)
        for sid, cnt in tx_counts.items():
            if cnt:
                counts[sid] = cnt

    return counts


def _step_count_with_legacy_fallback(conn, session_id: str) -> int:
    cnt = _count(conn, "moves", session_id)
    if cnt:
        return cnt
    cnt = _count(conn, "step_ledger", session_id)
    if cnt:
        return cnt
    return _count(conn, "transaction_ledger", session_id)


def _replay_lifecycle_audit_rows(
    audit_rows: Sequence[tuple[Any, Any, Any, Any]],
) -> dict[str, Any]:
    """Replay ordered ``session_lifecycle_audit`` rows for one session into conflict flags."""
    import json

    info: dict[str, Any] = {
        "was_completed_or_partial": False,
        "incomplete_undo": False,
        "conflicts_count": 0,
        "conflict_paths": [],
        "error_details": None,
    }
    for prev_st, new_st, err_det, raw_meta in audit_rows:
        p_norm = str(prev_st or "").strip().lower()
        n_norm = str(new_st or "").strip().lower()
        if p_norm in ("completed", "partially_rolled_back") or n_norm in (
            "completed",
            "partially_rolled_back",
        ):
            info["was_completed_or_partial"] = True
        meta: dict[str, Any] = {}
        if isinstance(raw_meta, str) and raw_meta:
            try:
                parsed = json.loads(raw_meta)
                if isinstance(parsed, dict):
                    meta = parsed
            except ValueError:
                meta = {}
        if n_norm in ("partially_rolled_back", "failed"):
            c_cnt = int(meta.get("conflicts_count") or 0)
            inc_undo = bool(meta.get("incomplete_undo"))
            err_str = str(err_det or "").strip()
            is_rb_err = any(
                tok in err_str.lower()
                for tok in (
                    "rollback incomplete",
                    "recovery incomplete",
                    "undo conflict",
                    "hash mismatch",
                )
            )
            if c_cnt > 0 or inc_undo or is_rb_err:
                info["incomplete_undo"] = True
                info["conflicts_count"] = c_cnt
                info["conflict_paths"] = list(meta.get("conflict_paths") or [])
                if err_str:
                    info["error_details"] = err_str
            elif (
                p_norm in ("completed", "partially_rolled_back") and n_norm == "failed"
            ):
                info["incomplete_undo"] = True
                if err_str:
                    info["error_details"] = err_str
            else:
                # Settled selective or missing-target partial rollback clears prior undo conflict marker
                info["incomplete_undo"] = False
                info["conflicts_count"] = 0
                info["conflict_paths"] = []
                info["error_details"] = None
    return info


def _inspect_lifecycle_audit(conn, session_id: str) -> dict[str, Any]:
    """Inspect ``session_lifecycle_audit`` for undo conflicts, rollback errors, or prior completion."""
    try:
        audit_rows = conn.execute(
            "SELECT previous_status, new_status, error_details, metadata "
            "FROM session_lifecycle_audit WHERE session_id = ? ORDER BY id ASC",
            (session_id,),
        ).fetchall()
    except Exception:  # noqa: BLE001 - table may not exist in legacy database
        return _replay_lifecycle_audit_rows(())
    return _replay_lifecycle_audit_rows(audit_rows)


def _batch_inspect_lifecycle_audit(
    conn, session_ids: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """Batch-load ``session_lifecycle_audit`` rows for candidate sessions and replay in memory."""
    from app.core.db_conn import DB_ERRORS
    from app.core.moves import _iter_chunks

    unique_sids = list(dict.fromkeys(str(sid) for sid in session_ids if sid))
    rows_by_sid: dict[str, list[tuple[Any, Any, Any, Any]]] = {
        sid: [] for sid in unique_sids
    }
    for chunk in _iter_chunks(unique_sids):
        placeholders = ", ".join("?" for _ in chunk)
        try:
            audit_rows = conn.execute(
                "SELECT session_id, previous_status, new_status, error_details, metadata "
                f"FROM session_lifecycle_audit WHERE session_id IN ({placeholders}) "
                "ORDER BY session_id, id ASC",
                tuple(chunk),
            ).fetchall()
        except DB_ERRORS:
            return {sid: _replay_lifecycle_audit_rows(()) for sid in unique_sids}
        for sid, prev_st, new_st, err_det, raw_meta in audit_rows:
            sid_key = str(sid)
            if sid_key in rows_by_sid:
                rows_by_sid[sid_key].append((prev_st, new_st, err_det, raw_meta))
    return {sid: _replay_lifecycle_audit_rows(rows_by_sid[sid]) for sid in unique_sids}


def find_abandoned_sessions(store=None) -> list:
    """Return the sessions a crash or conflicted undo left unfinished, newest first.

    Each returned dictionary classifies the session as ``interrupted_sort``
    (eligible for ``Resume`` using ``plan_path`` under the original ``session_id``)
    or ``incomplete_undo`` (highlighting ``Rollback`` or ``Clean`` with
    ``conflict_summary`` and ``can_resume=False``).
    """
    from app.core.db_conn import DB_ERRORS, get_db_connection
    from app.core.path_utils import get_session_base_dir
    from app.core.store import open_store

    store = store or open_store()
    abandoned = []
    candidate_statuses = (*UNFINISHED_STATUSES, "partially_rolled_back")
    session_base = get_session_base_dir()

    conn = get_db_connection(str(store.path))
    placeholders = ", ".join("?" for _ in candidate_statuses)
    rows = list(
        conn.execute(
            "SELECT session_id, base_dir, status FROM sessions "
            f"WHERE status IN ({placeholders}) ORDER BY timestamp DESC",
            candidate_statuses,
        ).fetchall()
    )
    seen_sids = {sid for sid, _b, _s in rows}
    try:
        orphan_intents = conn.execute(
            "SELECT DISTINCT m.session_id "
            "FROM moves m "
            "LEFT JOIN sessions s ON s.session_id = m.session_id "
            "WHERE m.state IN ('intent', 'failed') "
            "AND m.state = 'intent' "
            "AND m.session_id IS NOT NULL "
            "AND m.session_id != '' "
            "AND s.session_id IS NULL"
        ).fetchall()
        for (sid,) in orphan_intents:
            if sid and sid not in seen_sids:
                rows.append((sid, "", "uncommitted"))
                seen_sids.add(sid)
    except DB_ERRORS as exc:
        logger.debug("Skipping orphan moves lookup on legacy database: %s", exc)

    if not rows:
        return abandoned

    candidate_sids = [str(sid) for sid, _b, _s in rows]
    steps = _batch_step_counts_with_legacy_fallback(conn, candidate_sids)
    audit_by_sid = _batch_inspect_lifecycle_audit(conn, candidate_sids)

    for sid, base_dir, status in rows:
        sid_str = str(sid)
        branch_dir = os.path.join(base_dir, ".branches", sid_str) if base_dir else ""
        has_trapped = bool(branch_dir) and os.path.isdir(branch_dir)
        has_trapped = has_trapped and _has_files(branch_dir)
        audit_info = audit_by_sid.get(sid_str) or _replay_lifecycle_audit_rows(())
        step_cnt = steps.get(sid_str, 0)

        if status == "partially_rolled_back":
            if not has_trapped and not audit_info["incomplete_undo"]:
                continue
        elif status != "failed" and not step_cnt and not has_trapped:
            continue

        is_incomplete_undo = bool(
            status == "partially_rolled_back"
            or audit_info["incomplete_undo"]
            or (status == "failed" and audit_info["was_completed_or_partial"])
        )
        recovery_kind = "incomplete_undo" if is_incomplete_undo else "interrupted_sort"
        can_resume = not is_incomplete_undo

        cand_session_dir = session_base / sid_str
        session_dir_str = str(cand_session_dir)
        cand_plan = cand_session_dir / "plan.json"
        plan_path_str = str(cand_plan) if cand_plan.is_file() else None

        conflict_reasons: list[str] = []
        if audit_info.get("error_details"):
            conflict_reasons.append(str(audit_info["error_details"]))
        elif audit_info.get("conflicts_count", 0) > 0:
            conflict_reasons.append(
                f"{audit_info['conflicts_count']} modified file(s) had SHA-256 hash mismatches and were left in place."
            )
        if has_trapped:
            conflict_reasons.append(
                "Safety backup files remain in the .branches recovery folder."
            )
        conflict_summary = " ".join(conflict_reasons).strip() or None

        entry: dict[str, Any] = {
            "session_id": sid,
            "base_dir": base_dir,
            "status": status,
            "recovery_kind": recovery_kind,
            "can_resume": can_resume,
            "session_dir": session_dir_str,
            "plan_path": plan_path_str,
            "conflict_summary": conflict_summary,
            "conflict_count": int(audit_info.get("conflicts_count") or 0),
            "conflict_paths": list(audit_info.get("conflict_paths") or []),
            "has_trapped_files": has_trapped,
            "safety_folder": branch_dir if has_trapped else None,
        }
        if step_cnt:
            entry.update(
                has_step_ledger=True, step_count=step_cnt, uncommitted_batch=True
            )
        abandoned.append(entry)
    return abandoned


def has_remaining_undo_moves(session_entry: dict[str, Any], store: Any = None) -> bool:
    """Return True when ``session_entry`` is completed, cancelled, or partially reverted and still has undoable moves."""
    status = str(session_entry.get("status", "")).lower()
    if status not in ("completed", "partially_rolled_back", "cancelled"):
        return False
    if int(session_entry.get("step_count") or 0) <= 0:
        return False
    if not session_entry.get("session_id"):
        return False
    if (
        "completed_move_count" in session_entry
        and session_entry.get("completed_move_count") is not None
    ):
        return int(session_entry["completed_move_count"]) > 0
    return _session_has_moves_in_states(
        session_entry,
        ("done", "verified"),
        store=store,
        catch_all_errors=True,
    )


def select_latest_undoable_session(
    sessions: Sequence[dict[str, Any]] | None = None,
    *,
    store: Any = None,
    base_dir: str | None = None,
    preferred_session_id: str | None = None,
    include_fallback_undoable: bool = False,
) -> dict[str, Any] | None:
    """Return the newest eligible session for ``Ctrl+Z`` / CLI ``undo --latest``.

    Prefers the newest ``completed``, ``partially_rolled_back``, or ``cancelled``
    session with remaining undoable moves (or trash-only completed entries).
    When ``base_dir`` is provided, restricts matches to that workspace unless
    ``preferred_session_id`` matches. When ``include_fallback_undoable`` is True,
    falls back to the newest session passing :func:`can_undo_session`.
    """
    catalog = list_sessions(store=store) if sessions is None else sessions
    normalized_base = (
        os.path.normcase(os.path.normpath(os.path.abspath(base_dir)))
        if base_dir
        else ""
    )

    def _matches_scope(entry: dict[str, Any]) -> bool:
        if preferred_session_id and entry.get("session_id") == preferred_session_id:
            return True
        if not normalized_base:
            return True
        sess_base_raw = str(entry.get("base_dir", "") or "")
        if not sess_base_raw:
            return False
        sess_base = os.path.normcase(os.path.normpath(os.path.abspath(sess_base_raw)))
        return sess_base == normalized_base

    for entry in catalog:
        status = str(entry.get("status", "")).strip().lower()
        is_trash_only_completed = (
            status == "completed" and int(entry.get("trashed_count") or 0) > 0
        )
        if (
            not has_remaining_undo_moves(entry, store=store)
            and not is_trash_only_completed
        ):
            continue
        if not _matches_scope(entry):
            continue
        return entry

    if include_fallback_undoable:
        for entry in catalog:
            if not can_undo_session(entry, store=store):
                continue
            if not _matches_scope(entry):
                continue
            return entry

    return None


def mark_session_abandoned(session_id: str, store=None) -> None:
    """Record that the user chose to leave an unfinished session as it is."""
    from app.core.db_conn import get_db_connection
    from app.core.services import acquire_services
    from app.core.store import open_store

    store = store or open_store()
    with acquire_services(store) as services:

        def _write() -> None:
            conn = get_db_connection(str(store.path))
            with conn:
                services.history.state_machine.transition(
                    session_id, "abandoned", conn=conn
                )

        services.worker.execute_write(_write)


def _classify_rollback_error_text(
    message: str,
    *,
    has_missing_targets: bool = False,
) -> RollbackErrorKind:
    """Classify a rollback failure message into a structured error category."""
    lower = message.lower()
    if any(
        tok in lower
        for tok in ("hash mismatch", "undo conflict", "changed since the sort")
    ):
        return "hash_mismatch"
    if any(
        tok in lower
        for tok in (
            "permission denied",
            "permissionerror",
            "access is denied",
            "operation not permitted",
            "read-only file system",
            "locked",
        )
    ):
        return "permission_error"
    if has_missing_targets or any(
        tok in lower
        for tok in (
            "missing target",
            "no such file",
            "file not found",
            "cannot find the file",
        )
    ):
        return "missing_target"
    return "unknown"


def _classify_rollback_exception(exc: BaseException) -> RollbackErrorKind:
    """Classify an exception raised during abandoned-session rollback."""
    if isinstance(exc, PermissionError):
        return "permission_error"
    if isinstance(exc, FileNotFoundError):
        return "missing_target"
    msg = str(exc) or ""
    inferred = _classify_rollback_error_text(msg)
    if inferred != "unknown":
        return inferred
    if isinstance(exc, OSError):
        return "os_error"
    return "unknown"


def roll_back_abandoned_session(
    settings,
    session_info: dict,
    *,
    allow_missing: bool = False,
    ignore_missing: bool = False,
    selected_step_ids: Collection[int | str] | None = None,
) -> RecoveryRollbackResult:
    """Undo an unfinished session's moves and delete its session folder.

    The folder is deleted only when every move was undone, so a failed or
    partial rollback leaves the session files and safety storage in place.
    Returns a structured :class:`RecoveryRollbackResult` (truthy when ``ok``).
    """
    import shutil

    from app.core.path_utils import scrub_user_home_paths
    from app.core.pipeline import SortPipeline, parse_rollback_outcome
    from app.core.session import AppSession

    effective_allow_missing = bool(allow_missing or ignore_missing)
    base_dir = session_info.get("base_dir")
    session_id = session_info.get("session_id")
    if not (base_dir and session_id):
        return RecoveryRollbackResult(
            ok=False,
            session_id=str(session_id) if session_id else None,
            error_kind="invalid_session",
            message="Missing session ID or target directory.",
            rollback_completed=False,
        )

    undo_kwargs: dict[str, Any] = {
        "ignore_missing": effective_allow_missing,
        "allow_missing": effective_allow_missing,
    }
    if selected_step_ids is not None:
        undo_kwargs["selected_step_ids"] = list(selected_step_ids)

    try:
        temp_session = AppSession(settings, base_dir, session_id=session_id)
        try:
            result = SortPipeline(temp_session).undo(
                session_id,
                **undo_kwargs,
            )
        finally:
            temp_session.close()
    except Exception as e:  # noqa: BLE001 - a failed rollback must keep the session files, whatever the cause
        logger.error(f"Error during session rollback: {e}")
        error_kind = _classify_rollback_exception(e)
        raw_msg = str(e).strip() or type(e).__name__
        return RecoveryRollbackResult(
            ok=False,
            session_id=str(session_id),
            error_kind=error_kind,
            message=scrub_user_home_paths(raw_msg),
            conflict_paths=tuple(
                scrub_user_home_paths(str(p))
                for p in (session_info.get("conflict_paths") or ())
                if str(p).strip()
            ),
            rollback_completed=False,
        )

    raw_summary = getattr(result, "summary", None)
    summary = raw_summary if isinstance(raw_summary, dict) else {}
    missing_targets = tuple(
        scrub_user_home_paths(str(p))
        for p in (summary.get("missing_targets") or ())
        if str(p).strip()
    )
    outcome = parse_rollback_outcome(result)

    if not outcome.succeeded:
        failed_entries = list(getattr(result, "failed", ()) or ())
        logger.error(f"Session rollback left files in place: {failed_entries}")
        raw_error = outcome.error_message or "Rollback could not restore all files."
        error_kind = _classify_rollback_error_text(
            raw_error,
            has_missing_targets=bool(missing_targets),
        )
        return RecoveryRollbackResult(
            ok=False,
            session_id=str(session_id),
            error_kind=error_kind,
            message=scrub_user_home_paths(raw_error),
            restored_count=outcome.restored_count,
            conflict_paths=tuple(
                scrub_user_home_paths(str(p))
                for p in (session_info.get("conflict_paths") or ())
                if str(p).strip()
            ),
            missing_targets=missing_targets,
            rollback_completed=False,
            session_status=outcome.session_status,
        )

    if outcome.rollback_completed:
        session_dir = session_info.get("session_dir")
        if session_dir and os.path.exists(session_dir):
            shutil.rmtree(session_dir, ignore_errors=True)
    return RecoveryRollbackResult(
        ok=True,
        session_id=str(session_id),
        error_kind="none",
        message=f"Rolled back session '{session_id}'.",
        restored_count=outcome.restored_count,
        missing_targets=missing_targets,
        rollback_completed=outcome.rollback_completed,
        session_status=outcome.session_status,
    )


def forget_abandoned_session(session_info: dict, store=None) -> None:
    """Leave an unfinished session as it is and stop offering to recover it."""
    if session_info.get("session_id"):
        mark_session_abandoned(session_info["session_id"], store=store)


def get_session_moves(session_id: str, store=None) -> list[dict[str, Any]]:
    """Return recorded move operations for ``session_id`` from the app store."""
    from app.core.history import open_session_history

    ctx = open_session_history() if store is None else open_session_history(store)
    with ctx as history_mgr:
        return history_mgr.get_session_moves(session_id)


def get_session_move_details(
    session_id: str,
    *,
    store: Any = None,
    history_db_path: str | None = None,
) -> list[dict[str, Any]]:
    """Return read-only move rows for any session status, including trashed, failed, rolled-back, and abandoned rows."""
    if not session_id:
        return []
    from app.core.moves import list_session_moves_readonly
    from app.core.store import open_store

    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def _add_row(item: dict[str, Any]) -> None:
        key = str(item.get("step_id"))
        if key not in merged:
            order.append(key)
            merged[key] = dict(item)

    try:
        for item in get_session_moves(session_id, store=store):
            _add_row(item)
    except (OSError, RuntimeError, ValueError, TypeError):
        pass

    target_db_path = history_db_path
    if not target_db_path:
        if store is not None and getattr(store, "path", None):
            target_db_path = str(store.path)
        else:
            try:
                target_db_path = str(open_store().path)
            except (OSError, RuntimeError, ValueError):
                target_db_path = None

    if target_db_path and os.path.exists(target_db_path):
        for item in list_session_moves_readonly(target_db_path, session_id):
            _add_row(item)

    def _sort_key(k: str) -> tuple[int, int | str]:
        try:
            return (0, int(k))
        except ValueError:
            return (1, k)

    return [merged[k] for k in sorted(order, key=_sort_key)]


def search_session_moves(
    query: str,
    *,
    store: Any = None,
    history_db_path: str | None = None,
    session_ids: Collection[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Search recorded moves across sessions by case-insensitive substring on ``src`` and ``dst``."""
    needle = (query or "").strip()
    if not needle:
        return {}
    from app.core.moves import search_moves_by_path
    from app.core.store import open_store

    target_db_path = history_db_path
    if not target_db_path:
        if store is not None and getattr(store, "path", None):
            target_db_path = str(store.path)
        else:
            try:
                target_db_path = str(open_store().path)
            except (OSError, RuntimeError, ValueError):
                return {}
    if not target_db_path or not os.path.exists(target_db_path):
        return {}
    return search_moves_by_path(
        target_db_path,
        needle,
        session_ids=session_ids,
        exclude_snapshot_sessions=True,
    )


def count_session_moves(
    query: str,
    *,
    store: Any = None,
    history_db_path: str | None = None,
    session_ids: Collection[str] | None = None,
) -> dict[str, int]:
    """Count matching moves per session by case-insensitive substring on ``src`` and ``dst``."""
    needle = (query or "").strip()
    if not needle:
        return {}
    from app.core.moves import count_moves_by_path
    from app.core.store import open_store

    target_db_path = history_db_path
    if not target_db_path:
        if store is not None and getattr(store, "path", None):
            target_db_path = str(store.path)
        else:
            try:
                target_db_path = str(open_store().path)
            except (OSError, RuntimeError, ValueError):
                return {}
    if not target_db_path or not os.path.exists(target_db_path):
        return {}
    return count_moves_by_path(
        target_db_path,
        needle,
        session_ids=session_ids,
        exclude_snapshot_sessions=True,
    )


def preview_session_rollback(
    session_id: str | None,
    *,
    selected_step_ids: Collection[int | str] | None = None,
    ignore_missing: bool = False,
    allow_missing: bool = False,
    fallback_items: Sequence[dict[str, Any]] | None = None,
    store=None,
) -> dict[str, Any]:
    """Simulate a selective or full rollback without modifying files on disk."""
    from app.core.history import (
        HistoryManager,
        _filter_rollback_steps,
        open_session_history,
    )

    effective_allow_missing = bool(allow_missing or ignore_missing)
    if session_id:
        try:
            ctx = (
                open_session_history() if store is None else open_session_history(store)
            )
            with ctx as history_mgr:
                preview = history_mgr.preview_rollback(
                    session_id=session_id,
                    selected_step_ids=selected_step_ids,
                    ignore_missing=effective_allow_missing,
                    allow_missing=effective_allow_missing,
                )
            if preview.get("total_operations", 0) > 0 or not fallback_items:
                return preview
        except Exception:  # fall back to preloaded items when store is unavailable
            if fallback_items is None:
                raise

    steps_to_analyze = _filter_rollback_steps(
        list(fallback_items or []), selected_step_ids
    )
    return HistoryManager.simulate_rollback_steps(
        steps_to_analyze,
        session_id=session_id,
        ignore_missing=effective_allow_missing,
        allow_missing=effective_allow_missing,
    )
