"""Unit, concurrency, invalidation, and syscall-bound regression tests for RunScopedPathResolver."""

from __future__ import annotations

import concurrent.futures
import os
import threading
from collections import Counter
from pathlib import Path

import pytest

from smart_autosorter.config import Settings
from smart_autosorter.core.audit_reporter import generate_audit_report
from smart_autosorter.core.history import _move_aside_blocking_parents
from smart_autosorter.core.mover import _prune_emptied_dirs, is_subpath_or_equal
from smart_autosorter.core.path_utils import RunScopedPathResolver, safe_relpath
from smart_autosorter.core.pipeline import PipelineLifecycleState, SortPipeline
from smart_autosorter.core.session import AppSession

pytestmark = pytest.mark.cross_platform


def test_equivalence_with_safe_relpath_and_is_subpath_or_equal(
    tmp_path: Path,
) -> None:
    """RunScopedPathResolver matches safe_relpath and is_subpath_or_equal across edge cases."""
    base_dir = tmp_path / "workspace"
    outside_dir = tmp_path / "outside"
    base_dir.mkdir()
    outside_dir.mkdir()

    nested_dir = base_dir / "Docs" / "2026"
    nested_dir.mkdir(parents=True)
    existing_file = nested_dir / "report.txt"
    existing_file.write_text("hello", encoding="utf-8")
    outside_file = outside_dir / "secret.txt"
    outside_file.write_text("secret", encoding="utf-8")

    candidates: list[str] = [
        str(base_dir),
        str(existing_file),
        str(nested_dir),
        str(base_dir / "Missing" / "Sub" / "future.txt"),
        str(outside_file),
        str(outside_dir / "missing.txt"),
        str(base_dir / "Docs" / ".." / "Docs" / "2026" / "report.txt"),
    ]

    symlinks_supported = True
    inside_link = base_dir / "link_inside"
    escape_link = base_dir / "link_escape"
    broken_escape_link = base_dir / "link_broken_escape"
    file_escape_link = base_dir / "link_secret.txt"
    try:
        os.symlink(str(nested_dir), str(inside_link))
        os.symlink(str(outside_dir), str(escape_link))
        os.symlink(str(outside_dir / "does_not_exist"), str(broken_escape_link))
        os.symlink(str(outside_file), str(file_escape_link))
    except (OSError, NotImplementedError):
        symlinks_supported = False

    if symlinks_supported:
        candidates.extend(
            [
                str(inside_link / "report.txt"),
                str(inside_link / "new_file.txt"),
                str(escape_link / "secret.txt"),
                str(escape_link / "nested" / "new.txt"),
                str(file_escape_link),
            ]
        )

    resolver = RunScopedPathResolver(str(base_dir))

    # Run twice so both cold-cache and warm-cache lookups are verified.
    for _ in range(2):
        for cand in candidates:
            assert resolver.safe_relpath(cand, str(base_dir)) == safe_relpath(
                cand, str(base_dir)
            )
            assert resolver.is_subpath_or_equal(
                cand, str(base_dir)
            ) == is_subpath_or_equal(cand, str(base_dir))

    # Escaping symlinks (including broken escaping symlinks) must always be blocked.
    if symlinks_supported:
        assert resolver.is_subpath_or_equal(str(escape_link / "secret.txt")) is False
        assert (
            resolver.is_subpath_or_equal(str(escape_link / "nested" / "new.txt"))
            is False
        )
        assert resolver.is_subpath_or_equal(str(file_escape_link)) is False
        assert resolver.is_subpath_or_equal(str(broken_escape_link)) is False
        assert (
            resolver.is_subpath_or_equal(str(broken_escape_link / "child.txt")) is False
        )

    # Non-existent parent traversal escaping base_dir must be blocked.
    nonexistent_escape = str(base_dir / "ghost_dir" / ".." / ".." / "outside" / "x.txt")
    assert resolver.is_subpath_or_equal(nonexistent_escape, str(base_dir)) is False

    # Empty / None edge cases.
    standalone = RunScopedPathResolver()
    assert standalone.safe_relpath("", str(base_dir)) == safe_relpath("", str(base_dir))
    assert standalone.safe_relpath(str(existing_file), None) == safe_relpath(
        str(existing_file), None
    )
    assert standalone.is_subpath_or_equal(None, str(base_dir)) is False
    assert standalone.is_subpath_or_equal(str(existing_file), None) is False


def test_windows_drive_mismatch_and_case_insensitive_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Windows cross-drive safe_relpath falls back to abspath and boundary checks are case-insensitive."""
    base_dir = tmp_path / "Workspace"
    base_dir.mkdir()
    child_file = base_dir / "Sub" / "file.txt"
    child_file.parent.mkdir()
    child_file.write_text("data", encoding="utf-8")

    resolver = RunScopedPathResolver(str(base_dir))

    # Case-insensitive boundary match (mirrors mover.is_subpath_or_equal semantics).
    upper_child = str(child_file).upper()
    lower_base = str(base_dir).lower()
    assert resolver.is_subpath_or_equal(upper_child, lower_base) == is_subpath_or_equal(
        upper_child, lower_base
    )

    # Simulate Windows cross-drive ValueError from os.path.relpath.
    def _raise_cross_drive(_path: str, _start: str) -> str:
        raise ValueError("path is on mount 'D:', start on mount 'C:'")

    monkeypatch.setattr(os.path, "relpath", _raise_cross_drive)
    expected = safe_relpath("D:/Other/file.txt", "C:/Workspace")
    actual = resolver.safe_relpath("D:/Other/file.txt", "C:/Workspace")
    assert actual == expected
    assert actual == os.path.abspath("D:/Other/file.txt")


def test_ntfs_junction_and_windows_short_name_bypass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NTFS junctions and Windows 8.3 short names invoke Path.resolve instead of blind parent joining."""
    base_dir = tmp_path / "base"
    sub_dir = base_dir / "junction_dir"
    sub_dir.mkdir(parents=True)
    short_file = base_dir / "PROGRA~1.TXT"
    short_file.write_text("short", encoding="utf-8")

    resolver = RunScopedPathResolver(str(base_dir))
    # Prime base_dir in cache.
    resolver.resolve_path(base_dir)

    resolve_targets: list[str] = []
    orig_resolve = Path.resolve

    def _spy_resolve(self: Path, *args, **kwargs):
        resolve_targets.append(str(self))
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _spy_resolve)
    monkeypatch.setattr(
        "smart_autosorter.core.path_utils.is_junction_path",
        lambda p: os.path.normcase(p) == os.path.normcase(str(sub_dir)),
    )

    resolver.resolve_path(sub_dir)
    assert str(sub_dir) in resolve_targets

    resolve_targets.clear()
    monkeypatch.setattr(os, "name", "nt")
    resolver.resolve_path(short_file)
    assert str(short_file) in resolve_targets


def test_invalidation_on_prune_and_blocking_parent_move(tmp_path: Path) -> None:
    """Pruning emptied directories and moving aside blocking parents invalidate cached entries."""
    base_dir = tmp_path / "ws"
    base_dir.mkdir()

    # 1. _prune_emptied_dirs invalidates removed directory entries.
    empty_parent = base_dir / "EmptyParent"
    empty_child = empty_parent / "Nested"
    empty_child.mkdir(parents=True)

    resolver = RunScopedPathResolver(str(base_dir))
    resolver.resolve_path(empty_parent)
    resolver.resolve_path(empty_child)
    assert str(empty_child) in resolver._resolved_cache
    assert str(empty_parent) in resolver._resolved_cache

    _prune_emptied_dirs({str(empty_child)}, str(base_dir), path_resolver=resolver)
    assert not empty_child.exists()
    assert not empty_parent.exists()
    assert str(empty_child) not in resolver._resolved_cache
    assert str(empty_parent) not in resolver._resolved_cache

    # 2. _move_aside_blocking_parents invalidates the relocated blocking path.
    blocker = base_dir / "BlockedDir"
    blocker.write_text("blocking file", encoding="utf-8")
    resolver._resolved_cache[str(blocker)] = blocker.resolve()
    target_under_blocker = base_dir / "BlockedDir" / "restored.txt"

    _move_aside_blocking_parents(
        str(target_under_blocker), str(base_dir), path_resolver=resolver
    )
    assert not blocker.exists()
    assert str(blocker) not in resolver._resolved_cache


def test_context_scope_isolation_across_runs(tmp_path: Path) -> None:
    """Context-managed resolver never leaks across separate runs or after exceptions."""
    base_dir = tmp_path / "ws"
    base_dir.mkdir()
    assert RunScopedPathResolver.current() is None

    with RunScopedPathResolver(str(base_dir)) as run1:
        assert RunScopedPathResolver.current() is run1
        run1.resolve_path(base_dir)
        assert str(base_dir) in run1._resolved_cache

    assert RunScopedPathResolver.current() is None

    with pytest.raises(RuntimeError, match="boom"):
        with RunScopedPathResolver(str(base_dir)) as run2:
            assert RunScopedPathResolver.current() is run2
            raise RuntimeError("boom")

    assert RunScopedPathResolver.current() is None


def test_concurrent_worker_thread_safety(tmp_path: Path) -> None:
    """Concurrent worker threads safely resolve, check boundaries, and invalidate without races."""
    base_dir = tmp_path / "ws"
    outside_dir = tmp_path / "outside"
    base_dir.mkdir()
    outside_dir.mkdir()

    dirs = []
    for d in range(8):
        cat_dir = base_dir / f"Cat_{d}"
        cat_dir.mkdir()
        dirs.append(cat_dir)
        for i in range(15):
            (cat_dir / f"f_{i}.txt").write_text(f"{d}-{i}", encoding="utf-8")

    resolver = RunScopedPathResolver(str(base_dir))
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def _worker(worker_id: int) -> None:
        try:
            barrier.wait(timeout=5.0)
            cat_dir = dirs[worker_id]
            for round_idx in range(20):
                for i in range(15):
                    fpath = str(cat_dir / f"f_{i}.txt")
                    assert resolver.is_subpath_or_equal(fpath, str(base_dir)) is True
                    assert (
                        resolver.is_subpath_or_equal(
                            str(outside_dir / f"x_{i}.txt"), str(base_dir)
                        )
                        is False
                    )
                    rel = resolver.safe_relpath(fpath, str(base_dir)).replace("\\", "/")
                    assert rel == f"Cat_{worker_id}/f_{i}.txt"
                if round_idx % 5 == 0:
                    resolver.invalidate(cat_dir)
        except BaseException as exc:
            errors.append(exc)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_worker, wid) for wid in range(8)]
        for fut in futs:
            fut.result()

    assert errors == []


def test_bounded_realpath_calls_across_batch_execute_audit_and_undo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Batch execute, audit reporting, and undo perform O(1) workspace root realpath calls."""
    ws = tmp_path / "workspace"
    ws.mkdir()

    num_files = 60
    num_cats = 4
    plan: dict[str, dict] = {f"Cat_{d}": {} for d in range(num_cats)}
    for i in range(num_files):
        fname = f"doc_{i:03d}.txt"
        (ws / fname).write_text(f"payload {i}", encoding="utf-8")
        cat = f"Cat_{i % num_cats}"
        plan[cat][fname] = {
            "__type__": "file",
            "source_path": fname,
            "target_filename": fname,
        }

    settings = Settings()
    session = AppSession(settings, base_dir=str(ws))
    pipeline = SortPipeline(session, base_dir=str(ws), settings=settings)
    pipeline.transition_to(PipelineLifecycleState.PLANNING)
    pipeline.transition_to(PipelineLifecycleState.PLANNED)

    orig_realpath = os.path.realpath
    ws_norm = os.path.normcase(os.path.abspath(str(ws)))
    counts: Counter[str] = Counter()

    def _counted_realpath(p, *args, **kwargs):
        ps = os.fspath(p)
        if os.path.normcase(os.path.abspath(ps)) == ws_norm:
            counts["base_dir"] += 1
        counts["total"] += 1
        return orig_realpath(p, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", _counted_realpath)
    try:
        # 1. Execute (includes verification, move execution, pruning, and audit report)
        exec_res = pipeline.execute(plan)
        assert len(exec_res.moved) == num_files
        assert exec_res.session_id is not None
        assert counts["base_dir"] <= 5
        assert counts["total"] < num_files

        # 2. Standalone audit report over all moved records
        counts.clear()
        audit_records = [
            {
                "source_path": str(ws / f"doc_{i:03d}.txt"),
                "destination_path": str(
                    ws / f"Cat_{i % num_cats}" / f"doc_{i:03d}.txt"
                ),
                "pre_hash": "abc",
                "post_hash": "abc",
            }
            for i in range(num_files)
        ]
        report = generate_audit_report(str(ws), audit_records)
        assert report["total_files"] == num_files
        assert counts["base_dir"] == 1
        assert counts["total"] <= 1 + num_cats

        # 3. Undo rollback
        counts.clear()
        undo_res = pipeline.undo(exec_res.session_id)
        assert len(undo_res.moved) == num_files
        assert counts["base_dir"] == 1
        assert counts["total"] < num_files
    finally:
        monkeypatch.setattr(os.path, "realpath", orig_realpath)
        session.close()
