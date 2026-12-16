"""Roll back or forget an abandoned session, as the startup recovery prompt does."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from smart_autosorter.config import AppSettings
from smart_autosorter.core.session_catalog import (
    RecoveryRollbackResult,
    forget_abandoned_session,
    roll_back_abandoned_session,
)


def _session_info(tmp_path):
    session_dir = tmp_path / "sessions" / "sess_1"
    session_dir.mkdir(parents=True)
    return {
        "session_id": "sess_1",
        "base_dir": str(tmp_path),
        "session_dir": str(session_dir),
    }


def _undo_returning(result):
    pipeline = MagicMock()
    pipeline.return_value.undo.return_value = result
    return patch("smart_autosorter.core.pipeline.SortPipeline", pipeline)


def test_rollback_deletes_the_session_folder_once_every_move_is_undone(tmp_path):
    info = _session_info(tmp_path)
    with (
        patch("smart_autosorter.core.session.AppSession"),
        _undo_returning(SimpleNamespace(ok=True, failed=[], moved=["a.txt"])),
    ):
        res = roll_back_abandoned_session(AppSettings(), info)
        assert isinstance(res, RecoveryRollbackResult)
        assert res.ok is True
        assert bool(res) is True
        assert res.error_kind == "none"
        assert res.rollback_completed is True
    assert not (tmp_path / "sessions" / "sess_1").exists()


def test_partial_rollback_keeps_the_session_folder(tmp_path):
    info = _session_info(tmp_path)
    with (
        patch("smart_autosorter.core.session.AppSession"),
        _undo_returning(
            SimpleNamespace(
                ok=False,
                failed=[("a.txt", "Rollback incomplete: file hash mismatch")],
                summary={"error": "Rollback incomplete: file hash mismatch"},
            )
        ),
    ):
        res = roll_back_abandoned_session(AppSettings(), info)
        assert isinstance(res, RecoveryRollbackResult)
        assert res.ok is False
        assert bool(res) is False
        assert res.error_kind == "hash_mismatch"
        assert "hash mismatch" in res.message.lower()
    assert (tmp_path / "sessions" / "sess_1").exists()


def test_rollback_that_raises_keeps_the_session_folder_and_closes_the_session(
    tmp_path,
):
    info = _session_info(tmp_path)
    pipeline = MagicMock()
    pipeline.return_value.undo.side_effect = PermissionError("locked")
    with (
        patch("smart_autosorter.core.session.AppSession") as session_cls,
        patch("smart_autosorter.core.pipeline.SortPipeline", pipeline),
    ):
        res = roll_back_abandoned_session(AppSettings(), info)
        assert isinstance(res, RecoveryRollbackResult)
        assert res.ok is False
        assert bool(res) is False
        assert res.error_kind == "permission_error"
        assert "locked" in res.message.lower()
    session_cls.return_value.close.assert_called_once()
    assert (tmp_path / "sessions" / "sess_1").exists()


def test_rollback_classifies_missing_targets_and_forwards_selected_step_ids(tmp_path):
    info = _session_info(tmp_path)
    pipeline = MagicMock()
    pipeline.return_value.undo.return_value = SimpleNamespace(
        ok=False,
        failed=[("missing.txt", "Missing target file")],
        summary={
            "error": "Missing target file",
            "missing_targets": [str(tmp_path / "missing.txt")],
        },
    )
    with (
        patch("smart_autosorter.core.session.AppSession"),
        patch("smart_autosorter.core.pipeline.SortPipeline", pipeline),
    ):
        res = roll_back_abandoned_session(
            AppSettings(),
            info,
            selected_step_ids=[1, 2],
        )
        assert res.ok is False
        assert res.error_kind == "missing_target"
        assert len(res.missing_targets) == 1
        pipeline.return_value.undo.assert_called_once_with(
            "sess_1",
            ignore_missing=False,
            allow_missing=False,
            selected_step_ids=[1, 2],
        )


def test_rollback_without_a_folder_or_session_id_does_nothing(tmp_path):
    info = _session_info(tmp_path)
    with patch("smart_autosorter.core.session.AppSession") as session_cls:
        res_no_dir = roll_back_abandoned_session(
            AppSettings(), {**info, "base_dir": None}
        )
        assert res_no_dir.ok is False
        assert res_no_dir.error_kind == "invalid_session"
        res_no_sid = roll_back_abandoned_session(
            AppSettings(), {**info, "session_id": None}
        )
        assert res_no_sid.ok is False
        assert res_no_sid.error_kind == "invalid_session"
    session_cls.assert_not_called()
    assert (tmp_path / "sessions" / "sess_1").exists()


def test_forget_marks_a_store_session_abandoned():
    store = object()
    with patch("smart_autosorter.core.session_catalog.mark_session_abandoned") as mark:
        forget_abandoned_session({"session_id": "s"}, store=store)
    mark.assert_called_once_with("s", store=store)
