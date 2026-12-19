"""Partial-commit failure recording and journaled MoveLedger retry helpers."""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from typing import Any

from app.core.audit_reporter import generate_audit_report
from app.core.moves import (
    DEFAULT_MAX_RETRY_ATTEMPTS,
    _build_post_move_db_updates,
    format_move_failure,
)
from app.core.path_utils import safe_relpath
from app.core.recovery_errors import classify_move_error


def _flush_partial_commit_failures(
    moves: Any,
    session_id: str | None,
    failures: list[tuple[str, str, str | None, int | None, str | None]],
) -> None:
    """Commit buffered partial-commit failure entries to ``MoveLedger`` in one batch."""
    if not (moves is not None and session_id and failures):
        return
    try:
        if hasattr(moves, "_record_failed_moves"):
            moves._record_failed_moves(session_id, failures)
            return
        from app.core.mover import (
            MoveOpState,
            _record_move_intent,
            _record_move_state,
        )

        existing_failed: set[str] = set()
        if hasattr(moves, "list_moves"):
            existing_failed = {
                os.path.normcase(os.path.abspath(getattr(m, "src", "")))
                for m in moves.list_moves(session_id)
                if getattr(m, "state", None) == MoveOpState.FAILED.value
            }
        for source_path, planned_dst, pre_hash, _size, err_msg in failures:
            norm_src = os.path.normcase(os.path.abspath(source_path))
            if norm_src in existing_failed:
                continue
            seq = _record_move_intent(
                moves, session_id, source_path, planned_dst, pre_hash or ""
            )
            _record_move_state(
                moves,
                session_id,
                seq,
                MoveOpState.FAILED,
                required=False,
                error=err_msg,
            )
            existing_failed.add(norm_src)
    except Exception as ledger_err:  # noqa: BLE001 - ledger recording must never mask partial-commit recovery
        logging.debug(
            f"Could not record failed move ledger state for session {session_id}: {ledger_err}"
        )


def _record_partial_commit_failure_impl(
    *,
    base_dir: str,
    item: dict[str, Any],
    err: BaseException,
    session_id: str | None,
    history_manager: Any,
    db_lock: threading.Lock,
    audit_records: list[dict[str, Any]] | None,
    chunk_hash_map: dict[str, str] | None = None,
    path_map: dict[str, str] | None = None,
    pending_links: list[dict[str, Any]] | None = None,
    pending_failures: list[tuple[str, str, str | None, int | None, str | None]]
    | None = None,
) -> None:
    """Record or buffer a partial-commit failure while preserving bookkeeping and audit records."""
    from app.core.mover import (
        MoveVerificationStatus,
        _update_path_map_entry,
    )

    source_path = str(item.get("source_path") or "")
    if source_path and os.path.lexists(source_path):
        if path_map is not None:
            _update_path_map_entry(path_map, source_path, source_path, lock=db_lock)
        if pending_links is not None:
            norm_src = os.path.normcase(os.path.abspath(source_path))
            with db_lock:
                pending_links[:] = [
                    entry
                    for entry in pending_links
                    if os.path.normcase(os.path.abspath(entry.get("source_path", "")))
                    != norm_src
                ]
    current_dest = str(item.get("current_dest") or item.get("active_dest") or "")
    filename = str(item.get("filename") or os.path.basename(source_path))
    planned_dst = str(
        item.get("dest_path")
        or (
            os.path.normpath(os.path.join(base_dir, current_dest, filename))
            if (base_dir or current_dest or filename)
            else ""
        )
    )

    pre_hash = str(item.get("pre_hash") or "")
    if not pre_hash and chunk_hash_map and source_path and base_dir:
        rel_src = safe_relpath(source_path, base_dir).replace("\\", "/")
        pre_hash = str(chunk_hash_map.get(rel_src) or "")
    if not pre_hash and source_path and os.path.isfile(source_path):
        try:
            from app.core.extractor import get_file_hash

            pre_hash = get_file_hash(source_path)
        except OSError:
            pre_hash = ""

    size: int | None = None
    if source_path:
        try:
            if os.path.isfile(source_path) and not os.path.islink(source_path):
                size = os.lstat(source_path).st_size
        except OSError:
            size = None

    classification = classify_move_error(err)
    formatted_err = format_move_failure(classification.code, str(err))

    moves = getattr(history_manager, "moves", None) if history_manager else None
    if moves is not None and session_id and source_path:
        failure_entry = (
            source_path,
            planned_dst,
            pre_hash or None,
            size,
            formatted_err,
        )
        if pending_failures is not None:
            with db_lock:
                pending_failures.append(failure_entry)
        else:
            _flush_partial_commit_failures(moves, session_id, [failure_entry])

    if audit_records is not None:
        with db_lock:
            audit_records.append(
                {
                    "source_path": source_path,
                    "destination_path": planned_dst,
                    "pre_hash": pre_hash,
                    "post_hash": None,
                    "status": MoveVerificationStatus.MOVE_FAIL.value,
                    "error": str(err),
                    "failure_code": classification.code,
                    "failure_category": classification.category,
                    "retryable": classification.retryable,
                    "remediation": classification.remediation,
                    "remediation_steps": list(classification.remediation_steps),
                }
            )


def record_partial_commit_failure(
    *,
    base_dir: str,
    item: dict[str, Any],
    err: BaseException,
    session_id: str | None,
    history_manager: Any,
    db_lock: threading.Lock,
    audit_records: list[dict[str, Any]] | None,
    chunk_hash_map: dict[str, str] | None = None,
    path_map: dict[str, str] | None = None,
    pending_links: list[dict[str, Any]] | None = None,
) -> None:
    """Record a single-item failure in ``MoveLedger`` and ``audit_records`` without aborting the batch.

    Parameters
    ----------
    base_dir : str
        Target base directory for the sorting run.
    item : dict[str, Any]
        Prepared or raw move item dictionary that failed.
    err : BaseException
        Exception raised while preparing, resolving, or moving ``item``.
    session_id : str | None
        Active sort session identifier, if registered.
    history_manager : Any
        History manager instance owning ``MoveLedger``.
    db_lock : threading.Lock
        Synchronization lock guarding ``path_map``, ``pending_links``, and ``audit_records``.
    audit_records : list[dict[str, Any]] | None
        Shared post-sort verification audit record accumulator.
    chunk_hash_map : dict[str, str] | None, optional
        Pre-computed chunk hash map keyed by relative source path.
    path_map : dict[str, str] | None, optional
        Shared path map restored to keep unmoved source paths pointing at themselves.
    pending_links : list[dict[str, Any]] | None, optional
        Pending shortcut/symlink entries pruned when ``source_path`` stays unmoved.
    """
    _record_partial_commit_failure_impl(
        base_dir=base_dir,
        item=item,
        err=err,
        session_id=session_id,
        history_manager=history_manager,
        db_lock=db_lock,
        audit_records=audit_records,
        chunk_hash_map=chunk_hash_map,
        path_map=path_map,
        pending_links=pending_links,
        pending_failures=None,
    )


def execute_journaled_retry(
    base_dir: str,
    failed_items: list[dict[str, Any]],
    *,
    progress_callback: Any = None,
    db: Any = None,
    history_manager: Any = None,
    runtime_settings: Any = None,
    session_id: str | None = None,
    max_retries: int | None = None,
) -> dict[str, Any]:
    """Re-attempt failed file moves with ``MoveLedger`` journaling and collision-safe renames.

    Journals all retry attempts through ``MoveLedger`` and ``DBWorker`` (ADR 0003,
    ADR 0006) while enforcing collision-safe no-replace renames via
    ``_get_safe_path_with_reservations`` and ``resilient_move`` (ADR 0005).

    Parameters
    ----------
    base_dir : str
        Target base directory path.
    failed_items : list[dict[str, Any]]
        Failed item dictionaries (audit records or retry queue entries).
    progress_callback : Any, optional
        Optional progress emission callback receiving a float in ``[0.0, 1.0]``.
    db : Any, optional
        Optional database handle for batch path and verified-target updates.
    history_manager : Any, optional
        Optional history manager instance owning ``MoveLedger``.
    runtime_settings : Any, optional
        Optional application runtime settings.
    session_id : str | None, optional
        Optional sort session identifier to record retried moves into.
    max_retries : int | None, optional
        Maximum retry attempts before a failed move is dead-lettered. Defaults
        to ``DEFAULT_MAX_RETRY_ATTEMPTS``.

    Returns
    -------
    dict[str, Any]
        Updated execution summary containing regenerated audit report and ``session_id``.
    """
    from app.core.extractor import get_file_hash
    from app.core.mover import (
        MoveOpState,
        MoveVerificationStatus,
        _flush_chunk_completions_and_db,
        _get_safe_path_with_reservations,
        _record_move_intents_batch,
        is_subpath_or_equal,
    )
    from app.core.resilient_file_ops import resilient_move

    base_dir = os.path.normpath(base_dir) if base_dir else ""
    retried_records: list[dict[str, Any]] = []
    retry_completions: list[dict[str, Any]] = []
    db_updates_batch: list[dict[str, Any]] = []
    reserved_retry_dests: set[str] = set()
    retry_next_counters: dict[tuple[str, str, str], int] = {}
    total = len(failed_items)

    eff_session_id: str | None = session_id
    if not eff_session_id:
        for item in failed_items:
            cand_sid = item.get("session_id")
            if isinstance(cand_sid, str) and cand_sid:
                eff_session_id = cand_sid
                break

    moves = getattr(history_manager, "moves", None) if history_manager else None
    created_new_session = False
    if (
        history_manager is not None
        and not eff_session_id
        and failed_items
        and base_dir
        and hasattr(history_manager, "start_session")
    ):
        eff_session_id = history_manager.start_session(base_dir)
        created_new_session = bool(eff_session_id)

    quarantine_dir_name = (
        getattr(runtime_settings, "QUARANTINE_DIR_NAME", "_Compliance_Quarantine")
        or "_Compliance_Quarantine"
    )
    effective_max_retries = max(
        1,
        int(max_retries if max_retries is not None else DEFAULT_MAX_RETRY_ATTEMPTS),
    )
    verified_count = 0

    prior_failed_by_src: dict[str, tuple[str, int, int]] = {}
    prior_failed_by_eid: dict[str, tuple[str, int, int]] = {}
    if moves is not None and eff_session_id and hasattr(moves, "list_moves"):
        with contextlib.suppress(OSError, ValueError, RuntimeError):
            for existing_move in moves.list_moves(eff_session_id):
                if getattr(existing_move, "state", None) == MoveOpState.FAILED.value:
                    m_seq = int(getattr(existing_move, "seq", 0))
                    m_retries = int(getattr(existing_move, "retry_count", 0) or 0)
                    m_src = str(getattr(existing_move, "src", "") or "")
                    if m_src:
                        norm_m_src = os.path.normcase(os.path.abspath(m_src))
                        prior_failed_by_src[norm_m_src] = (
                            eff_session_id,
                            m_seq,
                            m_retries,
                        )
                    prior_failed_by_eid[f"{eff_session_id}:{m_seq}"] = (
                        eff_session_id,
                        m_seq,
                        m_retries,
                    )

    prepared_entries: list[dict[str, Any]] = []
    for item in failed_items:
        src = item.get("source_path") or item.get("relative_source") or ""
        dst = item.get("destination_path") or item.get("relative_destination") or ""

        if src and not os.path.isabs(src) and base_dir:
            src = os.path.normpath(os.path.join(base_dir, src))
        if dst and not os.path.isabs(dst) and base_dir:
            dst = os.path.normpath(os.path.join(base_dir, dst))

        entry_id = str(item.get("entry_id") or "").strip() or None
        orig_sid: str | None = None
        orig_seq: int | None = None
        prev_retry_count = int(item.get("retry_count") or 0)
        if entry_id and entry_id in prior_failed_by_eid:
            orig_sid, orig_seq, db_retries = prior_failed_by_eid[entry_id]
            prev_retry_count = max(prev_retry_count, db_retries)
        elif entry_id and ":" in entry_id:
            sid_part, seq_part = entry_id.rsplit(":", 1)
            with contextlib.suppress(ValueError):
                orig_sid = sid_part
                orig_seq = int(seq_part)
        elif src:
            norm_src = os.path.normcase(os.path.abspath(src))
            if norm_src in prior_failed_by_src:
                orig_sid, orig_seq, db_retries = prior_failed_by_src[norm_src]
                prev_retry_count = max(prev_retry_count, db_retries)

        pre_hash = item.get("pre_hash") or ""
        if src and os.path.isfile(src) and not os.path.islink(src):
            with contextlib.suppress(OSError):
                pre_hash = get_file_hash(src)

        move_error: str | None = None
        move_exc: BaseException | None = None
        target_dst = dst
        ready_to_move = False
        intent_size: int | None = None

        if src and os.path.lexists(src) and dst:
            try:
                if base_dir and not is_subpath_or_equal(dst, base_dir):
                    raise ValueError(
                        f"Runtime boundary violation: Destination path '{dst}' attempts to escape target base directory '{base_dir}'."
                    )
                dst_dir = os.path.dirname(dst)
                if dst_dir:
                    os.makedirs(dst_dir, exist_ok=True)
                    target_dst = os.path.normpath(
                        _get_safe_path_with_reservations(
                            dst_dir,
                            os.path.basename(dst),
                            src,
                            reserved_retry_dests,
                            next_counters=retry_next_counters,
                        )
                    )
                    reserved_retry_dests.add(
                        os.path.normcase(os.path.abspath(target_dst))
                    )
                else:
                    target_dst = dst

                try:
                    if os.path.isfile(src) and not os.path.islink(src):
                        intent_size = os.lstat(src).st_size
                except OSError:
                    intent_size = None
                ready_to_move = True
            except Exception as err:  # noqa: BLE001 - capture per-item retry error without aborting remaining items
                move_exc = err
                move_error = str(err)
                logging.error(f"Retry move failed for {src} -> {target_dst}: {err}")
        elif not (src and os.path.lexists(src)):
            move_exc = FileNotFoundError(
                f"Source file does not exist: {src}"
                if src
                else "Source file does not exist"
            )
            move_error = "Source file does not exist or move failed"

        prepared_entries.append(
            {
                "src": src,
                "dst": dst,
                "target_dst": target_dst,
                "pre_hash": pre_hash,
                "intent_size": intent_size,
                "ready_to_move": ready_to_move,
                "move_error": move_error,
                "move_exc": move_exc,
                "move_seq": None,
                "entry_id": entry_id,
                "orig_sid": orig_sid,
                "orig_seq": orig_seq,
                "prev_retry_count": prev_retry_count,
            }
        )

    ready_entries = [entry for entry in prepared_entries if entry["ready_to_move"]]
    if ready_entries:
        # Commit all pre-move retry intents in one batch before moving any bytes (ADR 0006).
        intents_payload = [
            (
                entry["src"],
                entry["target_dst"],
                entry["pre_hash"] or None,
                entry["intent_size"],
            )
            for entry in ready_entries
        ]
        try:
            assigned_seqs = _record_move_intents_batch(
                moves, eff_session_id, intents_payload
            )
            for entry, seq in zip(ready_entries, assigned_seqs):
                entry["move_seq"] = seq
        except Exception as err:  # noqa: BLE001 - preserve ADR 0006: never move files without committed intents
            intent_error = str(err)
            for entry in ready_entries:
                entry["ready_to_move"] = False
                entry["move_error"] = intent_error
                entry["move_exc"] = err
                logging.error(
                    f"Retry move failed for {entry['src']} -> {entry['target_dst']}: {err}"
                )

    pre_intent_retry_updates: list[tuple[str, int, str, str]] = []

    for idx, entry in enumerate(prepared_entries):
        src = entry["src"]
        dst = entry["dst"]
        target_dst = entry["target_dst"]
        pre_hash = entry["pre_hash"]
        post_hash = None
        move_error = entry["move_error"]
        move_exc = entry["move_exc"]
        move_seq = entry["move_seq"]
        prev_retry_count = int(entry["prev_retry_count"] or 0)
        classification = None
        next_retry_count = prev_retry_count
        dead_lettered_at: float | None = None

        if entry["ready_to_move"]:
            try:
                dst = resilient_move(src, target_dst)
            except Exception as err:  # noqa: BLE001 - capture per-item retry error without aborting remaining items
                move_exc = err
                move_error = str(err)
                classification = classify_move_error(move_exc)
                next_retry_count = prev_retry_count + 1
                if (
                    not classification.retryable
                    or next_retry_count >= effective_max_retries
                ):
                    dead_lettered_at = time.time()
                formatted_err = format_move_failure(classification.code, move_error)
                logging.error(f"Retry move failed for {src} -> {target_dst}: {err}")
                if move_seq is not None:
                    retry_completions.append(
                        {
                            "seq": move_seq,
                            "state": MoveOpState.FAILED.value,
                            "error": formatted_err,
                            "retry_count": next_retry_count,
                            "dead_lettered_at": dead_lettered_at,
                            "required": False,
                        }
                    )

        if not move_error and dst and os.path.exists(dst):
            try:
                post_hash = get_file_hash(dst)
            except OSError:
                post_hash = None

            if not pre_hash:
                pre_hash = post_hash

            status = (
                MoveVerificationStatus.VERIFIED_PASS
                if (pre_hash == post_hash)
                else MoveVerificationStatus.MISMATCH_FAIL
            )
            if status == MoveVerificationStatus.VERIFIED_PASS:
                if move_seq is not None:
                    retry_completions.append(
                        {
                            "seq": move_seq,
                            "state": MoveOpState.VERIFIED.value,
                            "dst": dst,
                            "displaced": None,
                            "required": True,
                        }
                    )
                verified_count += 1
                if base_dir:
                    src_rel = safe_relpath(src, base_dir).replace("\\", "/")
                    dst_rel = safe_relpath(dst, base_dir).replace("\\", "/")
                    db_updates_batch.extend(
                        _build_post_move_db_updates(
                            base_dir,
                            src_rel,
                            dst_rel,
                            file_hash=post_hash,
                            root_folder_as_none=False,
                            exclude_verified_folder=quarantine_dir_name,
                        )
                    )
            else:
                move_error = "Pre-sort and post-sort SHA-256 hash mismatch"
                classification = classify_move_error(move_error)
                next_retry_count = prev_retry_count + 1
                if (
                    not classification.retryable
                    or next_retry_count >= effective_max_retries
                ):
                    dead_lettered_at = time.time()
                formatted_err = format_move_failure(classification.code, move_error)
                if move_seq is not None:
                    retry_completions.append(
                        {
                            "seq": move_seq,
                            "state": MoveOpState.DONE.value,
                            "dst": dst,
                            "displaced": None,
                            "error": formatted_err,
                            "retry_count": next_retry_count,
                            "dead_lettered_at": dead_lettered_at,
                            "required": True,
                        }
                    )
        else:
            status = MoveVerificationStatus.MOVE_FAIL
            if not move_error:
                move_error = "Source file does not exist or move failed"
            if classification is None:
                classification = classify_move_error(move_exc or move_error)
                next_retry_count = prev_retry_count + 1
                if (
                    not classification.retryable
                    or next_retry_count >= effective_max_retries
                ):
                    dead_lettered_at = time.time()
                if (
                    move_seq is None
                    and entry["orig_sid"]
                    and entry["orig_seq"] is not None
                ):
                    pre_intent_retry_updates.append(
                        (
                            entry["orig_sid"],
                            int(entry["orig_seq"]),
                            move_error,
                            classification.code,
                        )
                    )

        rec: dict[str, Any] = {
            "source_path": src,
            "destination_path": dst,
            "pre_hash": pre_hash,
            "post_hash": post_hash,
            "status": status.value,
            "error": (
                move_error if status != MoveVerificationStatus.VERIFIED_PASS else None
            ),
        }
        if (
            status != MoveVerificationStatus.VERIFIED_PASS
            and classification is not None
        ):
            rec["failure_code"] = classification.code
            rec["failure_category"] = classification.category
            rec["retryable"] = classification.retryable
            rec["remediation"] = classification.remediation
            rec["remediation_steps"] = list(classification.remediation_steps)
            rec["retry_count"] = next_retry_count
            rec["dead_lettered_at"] = dead_lettered_at
            rec["is_dead_letter"] = dead_lettered_at is not None
        if entry["entry_id"]:
            rec["entry_id"] = entry["entry_id"]
        if eff_session_id:
            rec["session_id"] = eff_session_id
        retried_records.append(rec)

        if progress_callback:
            try:
                progress_callback((idx + 1) / total if total > 0 else 1.0)
            except Exception as cb_err:  # noqa: BLE001 - UI progress callbacks must never break retry completion
                logging.debug(f"Retry progress callback ignored error: {cb_err}")

    _flush_chunk_completions_and_db(
        db, moves, eff_session_id, retry_completions, db_updates_batch
    )
    if (
        pre_intent_retry_updates
        and moves is not None
        and hasattr(moves, "record_retry_failure")
    ):
        for orig_sid, orig_seq, err_text, err_code in pre_intent_retry_updates:
            with contextlib.suppress(OSError, ValueError, RuntimeError):
                moves.record_retry_failure(
                    orig_sid,
                    orig_seq,
                    error=err_text,
                    failure_code=err_code,
                    max_retries=effective_max_retries,
                )

    if history_manager is not None and eff_session_id:
        if verified_count > 0 and hasattr(history_manager, "complete_session"):
            curr_status = None
            hm_db_path = getattr(history_manager, "db_path", None)
            if isinstance(hm_db_path, str) and os.path.exists(hm_db_path):
                try:
                    from app.core.db_conn import get_db_connection

                    s_row = (
                        get_db_connection(hm_db_path)
                        .execute(
                            "SELECT status FROM sessions WHERE session_id = ?",
                            (eff_session_id,),
                        )
                        .fetchone()
                    )
                    curr_status = str(s_row[0]).lower() if s_row and s_row[0] else None
                except Exception:  # noqa: BLE001 - best-effort status lookup before completion transition
                    curr_status = None
            if curr_status != "partially_rolled_back":
                try:
                    history_manager.complete_session(eff_session_id)
                except Exception as comp_err:  # noqa: BLE001 - keep existing settled status when transition is a no-op
                    logging.debug(
                        f"Session {eff_session_id} status kept as-is after retry: {comp_err}"
                    )
        elif (
            created_new_session
            and verified_count == 0
            and hasattr(history_manager, "_transition_session_status")
        ):
            try:
                hm_db = getattr(history_manager, "db", None)
                hm_worker = getattr(hm_db, "worker", None)
                if hm_worker is not None and hasattr(hm_worker, "execute_write"):
                    hm_worker.execute_write(
                        lambda: history_manager._transition_session_status(
                            eff_session_id, "failed"
                        )
                    )
                else:
                    history_manager._transition_session_status(eff_session_id, "failed")
            except Exception as fail_err:  # noqa: BLE001 - best-effort failed status update on newly created retry session
                logging.debug(
                    f"Could not mark newly created retry session {eff_session_id} failed: {fail_err}"
                )

    report = generate_audit_report(base_dir, retried_records, session_id=eff_session_id)
    res: dict[str, Any] = {
        "base_dir": base_dir,
        "retried_count": total,
        "audit_report": report,
    }
    if eff_session_id is not None:
        res["session_id"] = eff_session_id
    return res
