"""CLI tests for `sort` held-item reporting and `review <list|approve|move|dismiss>` subcommands."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from app.cli import handle_cli_command
from app.config import AppSettings
from app.core.pipeline import compute_review_file_hash
from app.core.services import acquire_services
from app.main import build_parser, handle_sort_command


def _run_review_cli(argv: list[str], settings: AppSettings) -> tuple[int, str, str]:
    parser = build_parser()
    args = parser.parse_args(argv)
    out = io.StringIO()
    err = io.StringIO()
    code = 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            handle_cli_command(args, settings)
        except SystemExit as exc:
            code = int(exc.code) if isinstance(exc.code, int) else 1
    return code, out.getvalue(), err.getvalue()


def test_cli_sort_holds_ambiguous_files_and_reports_in_json(
    tmp_path: Path, monkeypatch
):
    """CLI sort holds ambiguous files in place, returns held_for_review in --json, and exits 0."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    ambig = ws / "unclassified.xyz999"
    ambig.write_bytes(b"opaque-bytes")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    parser = build_parser()
    args = parser.parse_args(["sort", str(ws), "--json", "--yes"])

    out = io.StringIO()
    err = io.StringIO()
    exit_code = 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            handle_sort_command(args, settings)
        except SystemExit as exc:
            exit_code = int(exc.code) if isinstance(exc.code, int) else 1

    assert exit_code == 0, err.getvalue()
    payload = json.loads(out.getvalue())
    assert payload["held_count"] == 1
    assert len(payload["held_for_review"]) == 1
    assert payload["held_for_review"][0]["source_path"] == "unclassified.xyz999"
    assert payload["held_for_review"][0]["ambiguity_reason"] == "unsupported_fallback"
    assert ambig.is_file()
    assert not (ws / "Miscellaneous").exists()
    assert not (ws / "Review Required").exists()


def test_cli_review_list_approve_move_dismiss_and_stale_recovery(
    tmp_path: Path, monkeypatch
):
    """CLI review subcommands list, approve, move, dismiss, and surface stale-file recovery messages."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    f_approve = ws / "suggest_me.txt"
    f_approve.write_text("Suggested item", encoding="utf-8")
    f_move = ws / "move_me.txt"
    f_move.write_text("Manual move item", encoding="utf-8")
    f_dismiss = ws / "dismiss_me.txt"
    f_dismiss.write_text("Keep in place", encoding="utf-8")
    f_stale = ws / "stale_me.txt"
    f_stale.write_text("Vanishing file", encoding="utf-8")

    db_path = tmp_path / "review_cli.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        it_approve, _ = lease.db.upsert_review_queue_item(
            str(ws),
            "suggest_me.txt",
            compute_review_file_hash(str(f_approve)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.35,
        )
        it_move, _ = lease.db.upsert_review_queue_item(
            str(ws),
            "move_me.txt",
            compute_review_file_hash(str(f_move)),
            suggested_folder=None,
            ambiguity_reason="low_cohesion_cluster",
            confidence=0.18,
        )
        it_dismiss, _ = lease.db.upsert_review_queue_item(
            str(ws),
            "dismiss_me.txt",
            compute_review_file_hash(str(f_dismiss)),
            suggested_folder=None,
            ambiguity_reason="unsupported_fallback",
            confidence=0.0,
        )
        it_stale, _ = lease.db.upsert_review_queue_item(
            str(ws),
            "stale_me.txt",
            compute_review_file_hash(str(f_stale)),
            suggested_folder="Archive",
            ambiguity_reason="rejected_target",
            confidence=0.1,
        )
    finally:
        lease.close()

    # 1. review list --json
    code, out, err = _run_review_cli(
        ["review", "list", "--db-path", str(db_path), "--json"], settings
    )
    assert code == 0, err
    listed = json.loads(out)
    assert listed["count"] == 4

    # 2. review approve (uses suggested folder)
    code, out, err = _run_review_cli(
        [
            "review",
            "approve",
            str(it_approve["id"]),
            "--db-path",
            str(db_path),
            "--yes",
            "--json",
        ],
        settings,
    )
    assert code == 0, err
    approved = json.loads(out)
    assert approved["status"] == "approved"
    assert approved["destination_folder"] == "Finance"
    assert (ws / "Finance" / "suggest_me.txt").is_file()
    assert not f_approve.exists()

    # 3. review move --folder Legal/Contracts
    code, out, err = _run_review_cli(
        [
            "review",
            "move",
            str(it_move["id"]),
            "--folder",
            "Legal/Contracts",
            "--db-path",
            str(db_path),
            "--yes",
            "--json",
        ],
        settings,
    )
    assert code == 0, err
    moved = json.loads(out)
    assert moved["destination_folder"] == "Legal/Contracts"
    assert (ws / "Legal" / "Contracts" / "move_me.txt").is_file()
    assert not f_move.exists()

    # 4. review dismiss
    code, out, err = _run_review_cli(
        [
            "review",
            "dismiss",
            str(it_dismiss["id"]),
            "--db-path",
            str(db_path),
            "--json",
        ],
        settings,
    )
    assert code == 0, err
    dismissed = json.loads(out)
    assert dismissed["status"] == "dismissed"
    assert f_dismiss.is_file()

    # 5. stale file approve fails clearly with stale=True
    f_stale.unlink()
    code, out, err = _run_review_cli(
        ["review", "approve", str(it_stale["id"]), "--db-path", str(db_path), "--json"],
        settings,
    )
    assert code == 1
    stale_payload = json.loads(out)
    assert stale_payload["ok"] is False
    assert stale_payload["stale"] is True
    assert "no longer present" in stale_payload["error"].lower()


def test_cli_review_list_displays_provenance_in_json_and_text(
    tmp_path: Path, monkeypatch
):
    """review list includes provenance fields in --json and displays backend/fallback in human output."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    f1 = ws / "clustered_doc.txt"
    f1.write_text("Budget forecast", encoding="utf-8")
    f2 = ws / "legacy_doc.txt"
    f2.write_text("Legacy notes", encoding="utf-8")

    db_path = tmp_path / "review_prov.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        lease.db.upsert_review_queue_item(
            str(ws),
            "clustered_doc.txt",
            compute_review_file_hash(str(f1)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.31,
            clustering_backend="tfidf_fallback",
            fallback_reason="ONNX runtime missing",
            routed_by="clustering",
            routing_match="budget, forecast",
        )
        lease.db.upsert_review_queue_item(
            str(ws),
            "legacy_doc.txt",
            compute_review_file_hash(str(f2)),
            suggested_folder="Archive",
            ambiguity_reason="ambiguous",
            confidence=0.2,
        )
    finally:
        lease.close()

    code, out, err = _run_review_cli(
        ["review", "list", "--db-path", str(db_path), "--json"], settings
    )
    assert code == 0, err
    payload = json.loads(out)
    by_src = {it["source_path"]: it for it in payload["items"]}
    assert by_src["clustered_doc.txt"]["clustering_backend"] == "tfidf_fallback"
    assert by_src["clustered_doc.txt"]["fallback_reason"] == "ONNX runtime missing"
    assert by_src["clustered_doc.txt"]["routed_by"] == "clustering"
    assert by_src["clustered_doc.txt"]["routing_match"] == "budget, forecast"
    assert by_src["legacy_doc.txt"]["clustering_backend"] is None

    code, out, err = _run_review_cli(
        ["review", "list", "--db-path", str(db_path)], settings
    )
    assert code == 0, err
    assert "backend=tfidf_fallback" in out
    assert "fallback=ONNX runtime missing" in out
    assert "routed_by=clustering" in out
    assert "match=budget, forecast" in out
    assert "legacy_doc.txt" in out


def test_cli_review_approve_conflict_skip_and_quarantine_outcomes(
    tmp_path: Path, monkeypatch
):
    """CLI review approve surfaces conflict-skip errors and compliance quarantine holds clearly."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()

    skip_src = ws / "conflict.txt"
    skip_src.write_text("Incoming", encoding="utf-8")
    (ws / "Finance").mkdir()
    (ws / "Finance" / "conflict.txt").write_text("Existing", encoding="utf-8")

    sens_src = ws / "payroll_ssn.txt"
    sens_src.write_text("Confidential payroll SSN 123-45-6789", encoding="utf-8")

    db_path = tmp_path / "review_outcomes.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.CONFLICT_POLICY = "skip"
    settings.AUTO_QUARANTINE_RATINGS = ["HIGH", "CRITICAL"]

    lease = acquire_services(db_path=str(db_path))
    try:
        it_skip, _ = lease.db.upsert_review_queue_item(
            str(ws),
            "conflict.txt",
            compute_review_file_hash(str(skip_src)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.4,
        )
        it_sens, _ = lease.db.upsert_review_queue_item(
            str(ws),
            "payroll_ssn.txt",
            compute_review_file_hash(str(sens_src)),
            suggested_folder="Shared",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.35,
        )
    finally:
        lease.close()

    code, out, err = _run_review_cli(
        [
            "review",
            "approve",
            str(it_skip["id"]),
            "--db-path",
            str(db_path),
            "--yes",
            "--json",
        ],
        settings,
    )
    assert code == 1
    skip_payload = json.loads(out)
    assert skip_payload["ok"] is False
    assert skip_payload.get("skipped") is True
    assert skip_src.is_file()

    code, out, err = _run_review_cli(
        [
            "review",
            "approve",
            str(it_sens["id"]),
            "--db-path",
            str(db_path),
            "--yes",
            "--json",
        ],
        settings,
    )
    assert code == 0, err
    q_payload = json.loads(out)
    assert q_payload["status"] == "quarantined"
    assert q_payload["quarantined"] is True
    assert q_payload["destination_folder"] == "_Compliance_Quarantine"
    assert q_payload["requested_folder"] == "Shared"
    assert (ws / "_Compliance_Quarantine" / "payroll_ssn.txt").is_file()
    assert not (ws / "Shared" / "payroll_ssn.txt").exists()
