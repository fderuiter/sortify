"""Regression tests for move-scoped verification probing, indexed broken-link checks, and run-scoped path caching."""

from __future__ import annotations

import os
import statistics
import sys
import time
from pathlib import Path

import pytest

from app.core.link_manager import LinkManager
from app.core.mover import _ScopedSubpathChecker, is_subpath_or_equal
from app.core.verifier import VerificationEngine, VirtualFilesystemTracker, VirtualNode

pytestmark = pytest.mark.cross_platform


def _make_20_file_plan(base_dir: Path) -> dict:
    plan: dict[str, dict] = {"Documents": {}, "Media": {}}
    for i in range(20):
        fname = f"item_{i:02d}.txt"
        (base_dir / fname).write_text(f"payload {i}", encoding="utf-8")
        bucket = "Documents" if i < 10 else "Media"
        plan[bucket][fname] = {
            "__type__": "file",
            "source_path": fname,
            "target_filename": fname,
        }
    return plan


def test_verify_plan_integrity_bounded_syscalls_and_flat_latency_with_5000_unrelated_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """verify_plan_integrity performs O(moves) stat/lstat calls regardless of 5,000 unrelated/ignored files."""
    LinkManager.clear()
    base_dir = tmp_path / "workspace"
    base_dir.mkdir()
    plan = _make_20_file_plan(base_dir)

    orig_stat = os.stat
    orig_lstat = os.lstat

    def _run_counted() -> tuple[dict, int, int]:
        counts = {"stat": 0, "lstat": 0}

        def counted_stat(path, *args, **kwargs):
            counts["stat"] += 1
            return orig_stat(path, *args, **kwargs)

        def counted_lstat(path, *args, **kwargs):
            counts["lstat"] += 1
            return orig_lstat(path, *args, **kwargs)

        monkeypatch.setattr(os, "stat", counted_stat)
        monkeypatch.setattr(os, "lstat", counted_lstat)
        try:
            res = VerificationEngine.verify_plan_integrity(str(base_dir), plan)
        finally:
            monkeypatch.setattr(os, "stat", orig_stat)
            monkeypatch.setattr(os, "lstat", orig_lstat)
        return res, counts["stat"], counts["lstat"]

    # Baseline with 0 unrelated files
    res_clean, stat_clean, lstat_clean = _run_counted()
    assert res_clean["success"] is True

    # Populate 5,000 unrelated/ignored files across .git, node_modules, and untouched folders
    git_objects = base_dir / ".git" / "objects" / "ab"
    git_objects.mkdir(parents=True)
    node_pkg = base_dir / "node_modules" / "some-pkg"
    node_pkg.mkdir(parents=True)
    untouched = base_dir / "untouched_archive"
    untouched.mkdir(parents=True)

    for i in range(2000):
        (git_objects / f"obj_{i:04d}").write_bytes(b"x")
    for i in range(2000):
        (node_pkg / f"mod_{i:04d}.js").write_bytes(b"x")
    for i in range(1000):
        (untouched / f"old_{i:04d}.dat").write_bytes(b"x")

    res_crowded, stat_crowded, lstat_crowded = _run_counted()
    assert res_crowded["success"] is True

    # Syscall counts must stay bounded to O(moves) and identical to the 0-ignored-file workspace
    assert stat_crowded == stat_clean
    assert lstat_crowded == lstat_clean
    assert (stat_crowded + lstat_crowded) < 200

    # Latency stays flat and fast (well under 50 ms even on loaded CI runners)
    orig_trace = sys.gettrace()
    try:
        sys.settrace(None)
        timings = []
        for _ in range(5):
            t0 = time.perf_counter()
            VerificationEngine.verify_plan_integrity(str(base_dir), plan)
            timings.append(time.perf_counter() - t0)
    finally:
        sys.settrace(orig_trace)
    assert statistics.median(timings) < 0.05


def test_move_scoped_probing_detects_all_collision_types(tmp_path: Path) -> None:
    """Move-scoped probing preserves target_collision, target_is_directory, parent_directory_collision, and duplicate_target."""
    LinkManager.clear()
    base_dir = tmp_path / "ws"
    base_dir.mkdir()

    # Add unrelated files to ensure they don't interfere
    unrelated = base_dir / "unrelated"
    unrelated.mkdir()
    for i in range(100):
        (unrelated / f"u_{i}.txt").write_text("u", encoding="utf-8")

    # Sources
    for name in ("a.txt", "b.txt", "c.txt", "d.txt", "e.txt"):
        (base_dir / name).write_text(name, encoding="utf-8")

    # 1. Existing unmoved file at destination -> target_collision
    dest_docs = base_dir / "Docs"
    dest_docs.mkdir()
    (dest_docs / "a.txt").write_text("existing", encoding="utf-8")

    # 2. Existing directory at destination -> target_is_directory
    (dest_docs / "b.txt").mkdir()

    # 3. Existing file blocking ancestor directory -> parent_directory_collision
    (base_dir / "BlockedParent").write_text("i am a file", encoding="utf-8")

    plan = {
        "Docs": {
            "a.txt": {
                "__type__": "file",
                "source_path": "a.txt",
                "target_filename": "a.txt",
            },
            "b.txt": {
                "__type__": "file",
                "source_path": "b.txt",
                "target_filename": "b.txt",
            },
            "d.txt": {
                "__type__": "file",
                "source_path": "d.txt",
                "target_filename": "dup.txt",
                "confirmed": True,
            },
            "e.txt": {
                "__type__": "file",
                "source_path": "e.txt",
                "target_filename": "dup.txt",
                "confirmed": True,
            },
        },
        "BlockedParent": {
            "Nested": {
                "c.txt": {
                    "__type__": "file",
                    "source_path": "c.txt",
                    "target_filename": "c.txt",
                }
            }
        },
    }

    result = VerificationEngine.verify_plan_integrity(
        str(base_dir), plan, conflict_policy="skip"
    )
    collision_types = {c["type"] for c in result["collisions"]}
    assert "target_collision" in collision_types
    assert "target_is_directory" in collision_types
    assert "parent_directory_collision" in collision_types
    assert "duplicate_target" in collision_types
    assert result["has_critical_errors"] is True


def test_symlink_escape_blocked_in_verifier_and_mover(tmp_path: Path) -> None:
    """An existing ancestor symlink pointing outside base_dir is blocked by both mover and verifier."""
    LinkManager.clear()
    base_dir = tmp_path / "base"
    outside_dir = tmp_path / "outside"
    base_dir.mkdir()
    outside_dir.mkdir()

    escape_link = base_dir / "escape_link"
    try:
        os.symlink(str(outside_dir), str(escape_link))
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks not supported on this platform/privilege level")

    src_file = base_dir / "secret.txt"
    src_file.write_text("sensitive", encoding="utf-8")

    escaped_dest = str(escape_link / "nested" / "secret.txt")

    # Standalone is_subpath_or_equal blocks symlink escape
    assert is_subpath_or_equal(escaped_dest, str(base_dir)) is False

    # Run-scoped checker blocks symlink escape consistently across repeated cached lookups
    checker = _ScopedSubpathChecker(str(base_dir))
    assert checker.is_subpath_or_equal(escaped_dest) is False
    assert (
        checker.is_subpath_or_equal(str(escape_link / "nested" / "other.txt")) is False
    )
    assert checker.is_subpath_or_equal(str(base_dir / "safe" / "file.txt")) is True

    # Full verify_plan_integrity flags escaping_paths (not false parent_directory_collision)
    plan = {
        "escape_link": {
            "nested": {
                "secret.txt": {
                    "__type__": "file",
                    "source_path": "secret.txt",
                    "target_filename": "secret.txt",
                }
            }
        }
    }
    result = VerificationEngine.verify_plan_integrity(str(base_dir), plan)
    assert result["success"] is False
    assert result["has_critical_errors"] is True
    assert len(result["escaping_paths"]) == 1
    assert not any(
        c["type"] == "parent_directory_collision" for c in result["collisions"]
    )


def test_check_escaping_paths_caches_base_dir_and_unique_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """check_escaping_paths resolves base_dir once and each unique destination parent directory at most once."""
    base_dir = tmp_path / "base"
    base_dir.mkdir()

    num_dirs = 5
    for d in range(num_dirs):
        (base_dir / f"Category_{d}").mkdir()

    moves_list = []
    for i in range(500):
        cat = f"Category_{i % num_dirs}"
        src = str(base_dir / f"src_{i}.txt")
        dst = str(base_dir / cat / f"dst_{i}.txt")
        moves_list.append((f"src_{i}.txt", src, dst))

    resolve_calls = 0
    orig_resolve = Path.resolve

    def counted_resolve(self: Path, *args, **kwargs):
        nonlocal resolve_calls
        resolve_calls += 1
        return orig_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", counted_resolve)
    tracker = VirtualFilesystemTracker()
    escaping = tracker.check_escaping_paths(moves_list, str(base_dir))

    assert escaping == []
    # At most 1 resolve for base_dir + 1 per unique destination parent directory
    assert resolve_calls <= 1 + num_dirs


def test_unmoved_symlink_target_preserved_and_missing_or_moved_away_detected(
    tmp_path: Path,
) -> None:
    """Symlinks pointing to unmoved workspace files pass without full disk walk; missing/moved-away targets fail."""
    LinkManager.clear()
    base_dir = tmp_path / "ws"
    base_dir.mkdir()

    shared_dir = base_dir / "shared"
    shared_dir.mkdir()
    unmoved_target = shared_dir / "keep.txt"
    unmoved_target.write_text("unmoved", encoding="utf-8")

    moving_target = base_dir / "moving.txt"
    moving_target.write_text("moving", encoding="utf-8")

    link_unmoved = base_dir / "link_unmoved.txt"
    link_moved = base_dir / "link_moved.txt"
    link_missing = base_dir / "link_missing.txt"
    unmoved_broken_link = base_dir / "unmoved_broken.txt"

    try:
        os.symlink(os.path.join("shared", "keep.txt"), str(link_unmoved))
        os.symlink("moving.txt", str(link_moved))
        os.symlink("does_not_exist.txt", str(link_missing))
        os.symlink("also_missing.txt", str(unmoved_broken_link))
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks not supported on this platform/privilege level")

    LinkManager.register_link(str(base_dir), "unmoved_broken.txt")

    plan = {
        "Archive": {
            "moving.txt": {
                "__type__": "file",
                "source_path": "moving.txt",
                "target_filename": "moving.txt",
            },
        },
        "Links": {
            "link_unmoved.txt": {
                "__type__": "file",
                "source_path": "link_unmoved.txt",
                "target_filename": "link_unmoved.txt",
            },
            "link_moved.txt": {
                "__type__": "file",
                "source_path": "link_moved.txt",
                "target_filename": "link_moved.txt",
            },
            "link_missing.txt": {
                "__type__": "file",
                "source_path": "link_missing.txt",
                "target_filename": "link_missing.txt",
            },
        },
    }

    result = VerificationEngine.verify_plan_integrity(str(base_dir), plan)
    broken_paths = {os.path.basename(item["path"]) for item in result["broken_links"]}
    assert "link_unmoved.txt" not in broken_paths
    assert "link_moved.txt" not in broken_paths
    assert "link_missing.txt" in broken_paths
    assert "unmoved_broken.txt" in broken_paths

    # Verify a moved-away source still present on disk does not falsely satisfy os.path.exists fallback
    tracker = VirtualFilesystemTracker()
    src_moved_away = str(moving_target)
    dst_elsewhere = str(base_dir / "elsewhere" / "moving.txt")
    # Simulate a link whose resolved final target is src_moved_away (not in final_nodes)
    moves_list = [("moving.txt", src_moved_away, dst_elsewhere)]
    final_nodes = {
        str(base_dir / "dangling.lnk"): VirtualNode(
            str(base_dir / "dangling.lnk"),
            is_dir=False,
            inode=1,
            size=10,
            shortcut_target=str(base_dir / "moving.txt"),
        ),
    }
    # Because path_map remaps moving.txt -> dst_elsewhere and dst_elsewhere is NOT in final_nodes:
    broken = tracker.check_broken_links(moves_list, str(base_dir), final_nodes)
    assert len(broken) == 1

    LinkManager.clear()


def test_check_broken_links_indexed_500_symlinks_200_moves_and_dir_remap(
    tmp_path: Path,
) -> None:
    """check_broken_links scales cleanly on 500 symlinks x 200 moves and handles directory-ancestor remapping."""
    base_dir = tmp_path / "base"
    base_dir.mkdir()
    tracker = VirtualFilesystemTracker()

    moves_list = []
    # Include a directory move so ancestor-walk remapping is exercised
    dir_src = str(base_dir / "old_dir")
    dir_dst = str(base_dir / "new_dir")
    moves_list.append(("old_dir", dir_src, dir_dst))

    for i in range(199):
        src = str(base_dir / f"src_{i}.txt")
        dst = str(base_dir / "sorted" / f"src_{i}.txt")
        moves_list.append((f"src_{i}.txt", src, dst))

    final_nodes: dict[str, VirtualNode] = {}
    for i in range(199):
        dst = str(base_dir / "sorted" / f"src_{i}.txt")
        final_nodes[dst] = VirtualNode(dst, is_dir=False, inode=i + 1, size=10)

    # Remapped nested file inside new_dir exists in final_nodes
    nested_final = str(base_dir / "new_dir" / "sub" / "nested.txt")
    final_nodes[nested_final] = VirtualNode(
        nested_final, is_dir=False, inode=9999, size=10
    )

    # 500 symlinks: 498 pointing to moved files, 1 pointing inside old_dir (remapped), 1 broken
    for i in range(498):
        target = str(base_dir / f"src_{i % 199}.txt")
        link_p = str(base_dir / "links" / f"link_{i}.txt")
        final_nodes[link_p] = VirtualNode(
            link_p, is_dir=False, inode=10000 + i, size=10, symlink_target=target
        )

    remapped_link = str(base_dir / "links" / "remapped_dir_link.txt")
    final_nodes[remapped_link] = VirtualNode(
        remapped_link,
        is_dir=False,
        inode=20000,
        size=10,
        symlink_target=str(base_dir / "old_dir" / "sub" / "nested.txt"),
    )

    broken_link = str(base_dir / "links" / "broken_link.txt")
    final_nodes[broken_link] = VirtualNode(
        broken_link,
        is_dir=False,
        inode=20001,
        size=10,
        symlink_target=str(base_dir / "nonexistent.txt"),
    )

    orig_trace = sys.gettrace()
    try:
        sys.settrace(None)
        t0 = time.perf_counter()
        broken = tracker.check_broken_links(moves_list, str(base_dir), final_nodes)
        elapsed = time.perf_counter() - t0
    finally:
        sys.settrace(orig_trace)

    assert len(broken) == 1
    assert broken[0]["path"] == broken_link
    assert elapsed < 0.1


def test_populate_from_disk_prunes_ignored_directories(tmp_path: Path) -> None:
    """Direct calls to populate_from_disk prune .git, node_modules, and .sortifyignore directories."""
    base_dir = tmp_path / "repo"
    base_dir.mkdir()

    (base_dir / ".sortifyignore").write_text("ignored_custom/\n", encoding="utf-8")

    git_file = base_dir / ".git" / "HEAD"
    git_file.parent.mkdir(parents=True)
    git_file.write_text("ref: refs/heads/main\n", encoding="utf-8")

    nm_file = base_dir / "node_modules" / "pkg" / "index.js"
    nm_file.parent.mkdir(parents=True)
    nm_file.write_text("module.exports = {};\n", encoding="utf-8")

    custom_ignored = base_dir / "ignored_custom" / "secret.txt"
    custom_ignored.parent.mkdir(parents=True)
    custom_ignored.write_text("ignored", encoding="utf-8")

    visible_file = base_dir / "visible" / "doc.txt"
    visible_file.parent.mkdir(parents=True)
    visible_file.write_text("visible", encoding="utf-8")

    tracker = VirtualFilesystemTracker()
    tracker.populate_from_disk(str(base_dir))

    assert os.path.abspath(str(visible_file)) in tracker.nodes
    assert os.path.abspath(str(git_file)) not in tracker.nodes
    assert os.path.abspath(str(nm_file)) not in tracker.nodes
    assert os.path.abspath(str(custom_ignored)) not in tracker.nodes
