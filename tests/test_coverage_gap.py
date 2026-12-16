import hashlib
import os
from pathlib import Path
from unittest import mock

import pypdf

from smart_autosorter.core.cache import CacheManager
from smart_autosorter.core.db import Database
from smart_autosorter.core.db_worker import DBWorker
from smart_autosorter.core.extractor import (
    build_corpus_generator,
    extract_file_text,
    get_file_hash,
    process_item_worker,
)
from smart_autosorter.core.history import HistoryManager
from smart_autosorter.core.move_retry import execute_journaled_retry
from smart_autosorter.core.mover import (
    _get_safe_path_with_reservations,
    execute_moves,
    get_safe_path,
)

HistoryEnv = tuple[str, Database, CacheManager, HistoryManager, DBWorker]


def test_get_file_hash_exception(tmp_path):
    with mock.patch("builtins.open", side_effect=PermissionError):
        h = get_file_hash(str(tmp_path / "nonexistent.txt"))
        assert h == hashlib.sha256().hexdigest()


def test_extract_file_text_status_empty(tmp_path):
    file_path = tmp_path / "dummy.txt"
    with open(file_path, "w") as f:
        f.write("Some data")

    with mock.patch(
        "smart_autosorter.core.extractor_strategies.TxtExtractor.extract",
        return_value="   ",
    ):
        text = extract_file_text(str(file_path))
        assert text == "[STATUS:EMPTY]"


def test_extract_file_text_encrypted(tmp_path):
    with mock.patch(
        "smart_autosorter.core.extractor_strategies.registry.get_extractor"
    ) as mock_get:
        mock_ext = mock.MagicMock()
        mock_ext.extract.side_effect = pypdf.errors.FileNotDecryptedError("test")
        mock_get.return_value = mock_ext
        text = extract_file_text("dummy.pdf")
        assert text == "[STATUS:ENCRYPTED]"


def test_extract_file_text_exception(tmp_path):
    with mock.patch(
        "smart_autosorter.core.extractor_strategies.registry.get_extractor"
    ) as mock_get:
        mock_ext = mock.MagicMock()
        mock_ext.extract.side_effect = Exception("General Failure")
        mock_get.return_value = mock_ext
        text = extract_file_text("dummy.txt")
        assert text == "[STATUS:FAILED]"


def test_process_item_worker_already_processed(test_history_env: HistoryEnv):
    base_dir, db, *_ = test_history_env
    file_path = Path(base_dir) / "test.txt"
    file_path.write_text("hello")
    file_hash = get_file_hash(str(file_path))
    db.upsert_document(base_dir, "test.txt", file_hash, "hello")

    cb = mock.MagicMock()
    item, text, h = process_item_worker(base_dir, "test.txt", cb, db)
    assert text == "hello"
    assert h == file_hash
    cb.assert_called_once()


def test_process_item_worker_isdir(test_history_env: HistoryEnv):
    base_dir, db, *_ = test_history_env
    test_dir = Path(base_dir) / "my_dir"
    test_dir.mkdir()

    cb = mock.MagicMock()
    item, text, h = process_item_worker(base_dir, "my_dir", cb, db)
    assert text == "my_dir"
    assert h == ""
    cb.assert_called_once()


def test_process_item_worker_exception(test_history_env: HistoryEnv):
    base_dir, db, *_ = test_history_env
    cb = mock.MagicMock()
    with mock.patch(
        "smart_autosorter.core.scanner.parse_item_identifier",
        side_effect=Exception("Boom"),
    ):
        item, text, h = process_item_worker(base_dir, "test.txt", cb, db)
        assert item == "test.txt"
        assert text == ""
        assert h == ""
    cb.assert_called_once()


def test_build_corpus_generator_sequential_continue(test_history_env: HistoryEnv):
    base_dir, db, *_ = test_history_env
    file_path = Path(base_dir) / "test.txt"
    file_path.write_text("hello")
    file_hash = get_file_hash(str(file_path))
    db.upsert_document(base_dir, "test.txt", file_hash, "hello")

    gen = build_corpus_generator(
        base_dir,
        ["test.txt"],
        mock.MagicMock(),
        1,
        db=db,
        chunk_size=1,
        sequential=True,
    )
    chunks = list(gen)
    assert len(chunks) == 1
    assert "test.txt" in chunks[0]
    assert chunks[0]["test.txt"]["hash"] == file_hash

    gen2 = build_corpus_generator(
        base_dir,
        ["test.txt"],
        mock.MagicMock(),
        1,
        db=db,
        chunk_size=2,
        sequential=True,
    )
    chunks2 = list(gen2)
    assert len(chunks2) == 1
    assert "test.txt" in chunks2[0]
    assert chunks2[0]["test.txt"]["hash"] == file_hash


def test_build_corpus_generator_parallel_continue(test_history_env: HistoryEnv):
    base_dir, db, *_ = test_history_env
    file_path = Path(base_dir) / "test.txt"
    file_path.write_text("hello")
    file_hash = get_file_hash(str(file_path))
    db.upsert_document(base_dir, "test.txt", file_hash, "hello")

    gen = build_corpus_generator(
        base_dir,
        ["test.txt"],
        mock.MagicMock(),
        1,
        db=db,
        chunk_size=1,
        sequential=False,
    )
    chunks = list(gen)
    assert len(chunks) == 1
    assert "test.txt" in chunks[0]
    assert chunks[0]["test.txt"]["hash"] == file_hash

    gen2 = build_corpus_generator(
        base_dir,
        ["test.txt"],
        mock.MagicMock(),
        1,
        db=db,
        chunk_size=2,
        sequential=False,
    )
    chunks2 = list(gen2)
    assert len(chunks2) == 1
    assert "test.txt" in chunks2[0]
    assert chunks2[0]["test.txt"]["hash"] == file_hash


def test_mover_get_safe_path_samefile(tmp_path):
    f1 = tmp_path / "file.txt"
    f1.write_text("data")
    dest = tmp_path / "dest"
    dest.mkdir()
    f2 = dest / "file.txt"
    f2.write_text("data")

    with mock.patch(
        "smart_autosorter.core.mover.os.path.samefile",
        side_effect=OSError("Access Denied"),
    ):
        safe = get_safe_path(str(dest), "file.txt", str(f1))
        assert safe != str(f2)
        assert safe == str(dest / "file_1.txt")


def test_execute_moves_ignores_malformed_plan_nodes(test_history_env: HistoryEnv):
    base_dir, db, *_ = test_history_env
    keep = Path(base_dir) / "keep.txt"
    keep.write_text("data")
    execute_moves(base_dir, {"__type__": "directory"}, db, None)
    assert keep.read_text() == "data"


def test_execute_moves_without_target_filename_keeps_name(test_history_env: HistoryEnv):
    base_dir, db, *_ = test_history_env
    work_dir = Path(base_dir)
    f1 = work_dir / "test.txt"
    f1.write_text("data")
    plan = {
        "dest": {"test.txt": {"__type__": "file", "relative_source": "../test.txt"}}
    }
    execute_moves(base_dir, plan, db, None)
    assert (work_dir / "dest" / "test.txt").read_text() == "data"
    assert not f1.exists()


def test_execute_moves_moves_symlink_as_link(test_history_env: HistoryEnv):
    import sys

    if sys.platform == "win32":
        return
    base_dir, db, *_ = test_history_env
    work_dir = Path(base_dir)
    f1 = work_dir / "target.txt"
    f1.write_text("data")
    sym = work_dir / "link.txt"
    os.symlink("target.txt", str(sym))

    plan = {
        "dest": {
            "link.txt": {
                "__type__": "file",
                "relative_source": "../link.txt",
                "target_filename": "link.txt",
            }
        }
    }
    execute_moves(base_dir, plan, db, None)
    assert (work_dir / "dest" / "link.txt").is_symlink()
    assert not os.path.lexists(sym)


def test_extract_file_text_empty_file(tmp_path):
    file_path = tmp_path / "empty.txt"
    file_path.write_text("")
    with mock.patch(
        "smart_autosorter.core.extractor_strategies.TxtExtractor.extract",
        return_value="   ",
    ):
        text = extract_file_text(str(file_path))
        assert text == "[STATUS:EMPTY]"


def test_process_item_worker_missing_file(test_history_env: HistoryEnv):
    base_dir, db, *_ = test_history_env
    cb = mock.MagicMock()
    item, text, h = process_item_worker(base_dir, "does_not_exist", cb, db)
    assert text == ""
    assert h == ""


def test_mover_get_safe_path_no_source(tmp_path):
    f1 = tmp_path / "file.txt"
    f1.write_text("data")
    dest = tmp_path / "dest"
    dest.mkdir()
    f2 = dest / "file.txt"
    f2.write_text("data")

    # Missing coverage 27->36 (source_path is None)
    safe = get_safe_path(str(dest), "file.txt", None)
    assert safe == str(dest / "file_1.txt")


def test_mover_get_safe_path_source_missing(tmp_path):
    f1 = tmp_path / "file.txt"
    f1.write_text("data")
    dest = tmp_path / "dest"
    dest.mkdir()
    f2 = dest / "file.txt"
    f2.write_text("data")

    # source exists check fails
    safe = get_safe_path(str(dest), "file.txt", str(tmp_path / "missing.txt"))
    assert safe == str(dest / "file_1.txt")


class _CleanupSettings:
    CLEANUP_EMPTY_FOLDERS = True
    PROTECTED_PATHS: list[str] = []


class _NoCleanupSettings:
    CLEANUP_EMPTY_FOLDERS = False


def _delete_node(path, **extra):
    return {
        "__type__": "directory",
        "source_path": str(path),
        "status": "To Be Deleted",
        **extra,
    }


def test_execute_moves_deletes_empty_folder_marked_for_deletion(
    test_history_env: HistoryEnv,
):
    base_dir, db, _, history_manager, _ = test_history_env
    d1 = Path(base_dir) / "delme"
    d1.mkdir()

    summary = execute_moves(
        base_dir,
        {"delme": _delete_node(d1, protected=False)},
        db,
        history_manager,
        _CleanupSettings(),
    )

    assert not d1.exists()
    assert summary["deleted_folders"] == 1
    assert summary["protected_folders"] == 0


def test_execute_moves_cleanup_disabled(test_history_env: HistoryEnv):
    base_dir, db, _, history_manager, _ = test_history_env
    d1 = Path(base_dir) / "delme"
    d1.mkdir()

    summary = execute_moves(
        base_dir,
        {"delme": _delete_node(d1, protected=False)},
        db,
        history_manager,
        _NoCleanupSettings(),
    )

    assert d1.is_dir()
    assert summary["deleted_folders"] == 0
    assert summary["protected_folders"] == 1


def test_execute_moves_protected_folder(test_history_env: HistoryEnv):
    base_dir, db, _, history_manager, _ = test_history_env
    d1 = Path(base_dir) / "delme"
    d1.mkdir()

    summary = execute_moves(
        base_dir,
        {"delme": _delete_node(d1, protected=True)},
        db,
        history_manager,
        _CleanupSettings(),
    )

    assert d1.is_dir()
    assert summary["deleted_folders"] == 0
    assert summary["protected_folders"] == 1


def test_execute_moves_protected_paths_setting_keeps_folder(
    test_history_env: HistoryEnv,
):
    base_dir, db, _, history_manager, _ = test_history_env
    d1 = Path(base_dir) / "delme"
    d1.mkdir()

    class Settings(_CleanupSettings):
        PROTECTED_PATHS = [str(d1)]

    summary = execute_moves(
        base_dir,
        {"delme": _delete_node(d1, protected=False)},
        db,
        history_manager,
        Settings(),
    )

    assert d1.is_dir()
    assert summary["deleted_folders"] == 0
    assert summary["protected_folders"] == 1


def test_execute_moves_keeps_folder_marked_for_deletion_that_has_files(
    test_history_env: HistoryEnv,
):
    base_dir, db, _, history_manager, _ = test_history_env
    d1 = Path(base_dir) / "delme"
    d1.mkdir()
    (d1 / "late.txt").write_text("arrived after planning")

    summary = execute_moves(
        base_dir,
        {"delme": _delete_node(d1)},
        db,
        history_manager,
        _CleanupSettings(),
    )

    assert (d1 / "late.txt").read_text() == "arrived after planning"
    assert summary["deleted_folders"] == 0


def test_mover_optional_pylnk3_import_falls_back_to_none(tmp_path):
    # Run in a fresh interpreter so the import fallback is exercised without
    # reloading smart_autosorter.core.mover inside the shared test worker.
    import subprocess
    import sys

    code = (
        "import sys; sys.modules['pylnk3'] = None; "
        "import smart_autosorter.core.mover as m; "
        "assert m.pylnk3 is None"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(Path(__file__).resolve().parent.parent),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr


def test_execute_moves_renames_tracked_document(test_history_env: HistoryEnv):
    base_dir, db, *_ = test_history_env
    work_dir = Path(base_dir)
    f1 = work_dir / "test.txt"
    f1.write_text("data")
    plan = {
        "dest": {
            "test.txt": {
                "__type__": "file",
                "relative_source": "../test.txt",
                "target_filename": "test2.txt",
                "user_confirmed": True,
            }
        }
    }
    db.upsert_document(base_dir, "test.txt", "fake_hash", "data")

    execute_moves(base_dir, plan, db, None)
    assert (work_dir / "dest" / "test2.txt").read_text() == "data"


def test_execute_moves_loop_skip(test_history_env: HistoryEnv):
    base_dir, db, _, history_manager, _ = test_history_env
    work_dir = Path(base_dir)

    def make_plan():
        d1 = work_dir / "dir1"
        d2 = work_dir / "dir2"
        d1.mkdir(exist_ok=True)
        d2.mkdir(exist_ok=True)
        plan = {
            "dir1": {
                "__type__": "directory",
                "source_path": str(d1),
                "status": "Skipped",
                "protected": False,
            },
            "dir2": _delete_node(d2, protected=False),
        }
        return plan, d1, d2

    plan, d1, d2 = make_plan()
    with mock.patch(
        "smart_autosorter.core.verifier.VerificationEngine.get_moves", return_value=[]
    ):
        summary = execute_moves(base_dir, plan, db, history_manager, _CleanupSettings())
    # Only the folder marked for deletion goes; the skipped one stays.
    assert d1.is_dir()
    assert not d2.exists()
    assert summary["deleted_folders"] == 1

    plan, d1, d2 = make_plan()
    with mock.patch(
        "smart_autosorter.core.verifier.VerificationEngine.get_moves", return_value=[]
    ):
        summary = execute_moves(
            base_dir, plan, db, history_manager, _NoCleanupSettings()
        )
    assert d1.is_dir()
    assert d2.is_dir()
    assert summary["deleted_folders"] == 0


def test_execute_moves_find_dir_nodes_list(test_history_env: HistoryEnv):
    base_dir, db, _, history_manager, _ = test_history_env
    keep = Path(base_dir) / "keep"
    keep.mkdir()
    plan = {"__type__": "directory", "nested": [{"status": "Moved"}]}

    with mock.patch(
        "smart_autosorter.core.verifier.VerificationEngine.get_moves", return_value=[]
    ):
        summary = execute_moves(
            base_dir, plan, db, history_manager, _NoCleanupSettings()
        )

    assert not summary["cancelled"]
    assert summary["deleted_folders"] == 0
    assert keep.is_dir()


def test_remove_empty_dirs_exception(test_history_env: HistoryEnv):
    base_dir, db, _, history_manager, _ = test_history_env
    d1 = Path(base_dir) / "delme"
    d1.mkdir()

    with mock.patch("os.rmdir", side_effect=OSError("Busy")):
        summary = execute_moves(
            base_dir,
            {"delme": _delete_node(d1)},
            db,
            history_manager,
            _CleanupSettings(),
        )

    # A folder that can't be removed is left in place and not counted.
    assert d1.is_dir()
    assert summary["deleted_folders"] == 0


def test_safe_path_cached_counters_prepopulated_and_gaps(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    for name in ("doc.txt", "doc_1.txt", "doc_3.txt"):
        (dest / name).write_text("existing")

    next_counters: dict[tuple[str, str, str], int] = {}
    reserved: set[str] = set()
    resolved: list[str] = []

    # First chunk: fills gap doc_2.txt then doc_4.txt
    for i in range(2):
        src = tmp_path / f"src_{i}" / "doc.txt"
        src.parent.mkdir()
        src.write_text(f"payload-{i}")
        cand = _get_safe_path_with_reservations(
            str(dest), "doc.txt", str(src), reserved, next_counters=next_counters
        )
        reserved.add(os.path.normcase(os.path.abspath(cand)))
        resolved.append(os.path.basename(cand))

    for name in resolved:
        (dest / name).write_text("moved")

    # Simulate chunk boundary: reserved resets while next_counters persists
    reserved.clear()
    for i in range(2, 5):
        src = tmp_path / f"src_{i}" / "doc.txt"
        src.parent.mkdir()
        src.write_text(f"payload-{i}")
        cand = _get_safe_path_with_reservations(
            str(dest), "doc.txt", str(src), reserved, next_counters=next_counters
        )
        reserved.add(os.path.normcase(os.path.abspath(cand)))
        resolved.append(os.path.basename(cand))

    assert resolved == ["doc_2.txt", "doc_4.txt", "doc_5.txt", "doc_6.txt", "doc_7.txt"]

    # External write creates doc_8.txt mid-run; probing must advance safely to doc_9.txt
    (dest / "doc_8.txt").write_text("external")
    src_ext = tmp_path / "src_ext" / "doc.txt"
    src_ext.parent.mkdir()
    src_ext.write_text("payload-ext")
    cand_ext = _get_safe_path_with_reservations(
        str(dest), "doc.txt", str(src_ext), reserved, next_counters=next_counters
    )
    assert os.path.basename(cand_ext) == "doc_9.txt"


def test_safe_path_cached_counters_samefile_in_place(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    for name in ("report.txt", "report_1.txt", "report_2.txt", "report_3.txt"):
        (dest / name).write_text(name)

    next_counters: dict[tuple[str, str, str], int] = {}
    reserved: set[str] = set()

    external_src = tmp_path / "incoming" / "report.txt"
    external_src.parent.mkdir()
    external_src.write_text("incoming")

    first = _get_safe_path_with_reservations(
        str(dest),
        "report.txt",
        str(external_src),
        reserved,
        next_counters=next_counters,
    )
    assert os.path.basename(first) == "report_4.txt"
    reserved.add(os.path.normcase(os.path.abspath(first)))

    # In-place source at suffix k=2 (< cached counter 5) must still return itself
    in_place_suffixed = dest / "report_2.txt"
    assert _get_safe_path_with_reservations(
        str(dest),
        "report.txt",
        str(in_place_suffixed),
        reserved,
        next_counters=next_counters,
    ) == str(in_place_suffixed)

    # In-place source at unsuffixed base name must also return itself
    in_place_base = dest / "report.txt"
    assert _get_safe_path_with_reservations(
        str(dest),
        "report.txt",
        str(in_place_base),
        reserved,
        next_counters=next_counters,
    ) == str(in_place_base)

    # Subsequent external collision resumes at cached counter 5
    second_src = tmp_path / "incoming2" / "report.txt"
    second_src.parent.mkdir()
    second_src.write_text("incoming2")
    second = _get_safe_path_with_reservations(
        str(dest), "report.txt", str(second_src), reserved, next_counters=next_counters
    )
    assert os.path.basename(second) == "report_5.txt"


def test_safe_path_cached_counters_case_variants(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()

    next_counters: dict[tuple[str, str, str], int] = {}
    reserved: set[str] = set()
    names = ["Photo.JPG", "photo.jpg", "PHOTO.jpg"]
    resolved: list[str] = []

    with mock.patch(
        "smart_autosorter.core.mover.os.path.normcase", side_effect=str.lower
    ):
        for idx, fname in enumerate(names):
            src = tmp_path / f"src_{idx}" / fname
            src.parent.mkdir()
            src.write_text(f"img-{idx}")
            cand = _get_safe_path_with_reservations(
                str(dest), fname, str(src), reserved, next_counters=next_counters
            )
            reserved.add(os.path.normcase(os.path.abspath(cand)))
            resolved.append(os.path.basename(cand))

    assert resolved == ["Photo.JPG", "photo_1.jpg", "PHOTO_2.jpg"]


def test_safe_path_cached_counters_1000_file_collision_benchmark(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()

    next_counters: dict[tuple[str, str, str], int] = {}
    resolved_names: list[str] = []
    real_lexists = os.path.lexists
    lexists_calls = 0

    def counting_lexists(path):
        nonlocal lexists_calls
        lexists_calls += 1
        return real_lexists(path)

    with mock.patch(
        "smart_autosorter.core.mover.os.path.lexists", side_effect=counting_lexists
    ):
        for chunk_idx in range(10):
            reserved: set[str] = set()
            chunk_targets: list[str] = []
            for item_idx in range(100):
                src = str(tmp_path / f"c{chunk_idx}_f{item_idx}" / "file.txt")
                cand = _get_safe_path_with_reservations(
                    str(dest), "file.txt", src, reserved, next_counters=next_counters
                )
                reserved.add(os.path.normcase(os.path.abspath(cand)))
                chunk_targets.append(cand)
                resolved_names.append(os.path.basename(cand))
            for target in chunk_targets:
                Path(target).write_text("x")

    expected = ["file.txt"] + [f"file_{i}.txt" for i in range(1, 1000)]
    assert resolved_names == expected
    assert lexists_calls == 1000


def test_execute_moves_multi_chunk_collisions_bounded_lexists(
    test_history_env: HistoryEnv,
):
    base_dir, db, _, history_manager, _ = test_history_env
    work_dir = Path(base_dir)
    total_files = 120
    dest_folder: dict[str, dict[str, str]] = {}

    for idx in range(total_files):
        sub = work_dir / f"src_{idx:03d}"
        sub.mkdir()
        (sub / "dup.txt").write_text(f"content-{idx}")
        dest_folder[f"item_{idx:03d}"] = {
            "__type__": "file",
            "relative_source": f"../src_{idx:03d}/dup.txt",
            "target_filename": "dup.txt",
        }

    plan = {"target": dest_folder}
    real_lexists = os.path.lexists
    target_dir_norm = os.path.normcase(os.path.abspath(str(work_dir / "target")))
    target_lexists_calls = 0

    def counting_lexists(path):
        nonlocal target_lexists_calls
        if (
            os.path.normcase(os.path.abspath(os.path.dirname(str(path))))
            == target_dir_norm
        ):
            target_lexists_calls += 1
        return real_lexists(path)

    with mock.patch(
        "smart_autosorter.core.mover.os.path.lexists", side_effect=counting_lexists
    ):
        execute_moves(
            base_dir,
            plan,
            db,
            history_manager,
            batch_size=30,
        )

    moved_files = sorted(p.name for p in (work_dir / "target").iterdir())
    expected = sorted(["dup.txt"] + [f"dup_{i}.txt" for i in range(1, total_files)])
    assert moved_files == expected
    # Linear bound: O(K) target lexists checks (~5 per file across resolve/move/verify)
    # instead of O(K^2) (> 7,000 for 120 files)
    assert target_lexists_calls <= total_files * 6


def test_execute_journaled_retry_collisions_reuse_cached_counters(tmp_path):
    base_dir = tmp_path / "workspace"
    dest_dir = base_dir / "dest"
    dest_dir.mkdir(parents=True)

    total_retries = 40
    failed_items: list[dict[str, str]] = []
    for idx in range(total_retries):
        src = base_dir / f"retry_src_{idx}" / "item.txt"
        src.parent.mkdir(parents=True)
        src.write_text(f"retry-{idx}")
        failed_items.append(
            {
                "source_path": str(src),
                "destination_path": str(dest_dir / "item.txt"),
            }
        )

    real_lexists = os.path.lexists
    dest_dir_norm = os.path.normcase(os.path.abspath(str(dest_dir)))
    dest_lexists_calls = 0

    def counting_lexists(path):
        nonlocal dest_lexists_calls
        if (
            os.path.normcase(os.path.abspath(os.path.dirname(str(path))))
            == dest_dir_norm
        ):
            dest_lexists_calls += 1
        return real_lexists(path)

    with mock.patch(
        "smart_autosorter.core.mover.os.path.lexists", side_effect=counting_lexists
    ):
        result = execute_journaled_retry(str(base_dir), failed_items)

    assert result["retried_count"] == total_retries
    retried_files = sorted(p.name for p in dest_dir.iterdir())
    expected = sorted(["item.txt"] + [f"item_{i}.txt" for i in range(1, total_retries)])
    assert retried_files == expected
    # Linear bound: O(K) lexists checks (~4 per item across resolve/boundary/resilient_move)
    # instead of O(K^2) (> 900 for 40 colliding retries)
    assert dest_lexists_calls <= total_retries * 5
