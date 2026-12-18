"""Regression and parity tests for _ScanDirContext propagation in recursive scans."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core import scanner as scanner_mod
from app.core.link_manager import LinkManager
from app.core.scanner import ScanFilter, get_files_recursively


def _can_create_symlink(tmp_path: Path) -> bool:
    target = tmp_path / "_symlink_probe_target.txt"
    link = tmp_path / "_symlink_probe_link.txt"
    target.write_text("ok", encoding="utf-8")
    try:
        os.symlink(target, link)
    except OSError:
        return False
    finally:
        if link.is_symlink():
            link.unlink()
        if target.exists():
            target.unlink()
    return True


@pytest.mark.cross_platform
def test_recursive_scan_sortifyignore_and_path_norm_scale_with_dir_count(
    tmp_path: Path,
) -> None:
    """_load_sortifyignore_rules and path normalization scale with directory count, not file_count * depth."""

    def measure(files_per_leaf: int) -> tuple[int, int, int, int, int, int]:
        ws = tmp_path / f"tree_{files_per_leaf}"
        ws.mkdir()
        (ws / ".sortifyignore").write_text("*.ign\n!keep.ign\n", encoding="utf-8")

        dir_count = 1  # root
        leaf_dirs: list[Path] = []
        for branch in range(3):
            cur = ws / f"b{branch}"
            cur.mkdir()
            dir_count += 1
            (cur / ".sortifyignore").write_text("*.tmprule\n", encoding="utf-8")
            for level in range(1, 4):
                cur = cur / f"d{level}"
                cur.mkdir()
                dir_count += 1
            leaf_dirs.append(cur)

        for leaf in leaf_dirs:
            for idx in range(files_per_leaf):
                (leaf / f"doc_{idx:03d}.txt").write_text("hello", encoding="utf-8")
            (leaf / "skip.ign").write_text("ignored", encoding="utf-8")
            (leaf / "keep.ign").write_text("kept", encoding="utf-8")

        counts = {
            "load_rules": 0,
            "abspath": 0,
            "relpath": 0,
            "norm_boundary": 0,
        }
        orig_load = ScanFilter._load_sortifyignore_rules
        orig_abspath = os.path.abspath
        orig_relpath = os.path.relpath
        orig_norm = scanner_mod._norm_boundary_path

        def counting_load(self: ScanFilter, *args, **kwargs):
            counts["load_rules"] += 1
            return orig_load(self, *args, **kwargs)

        def counting_abspath(path):
            counts["abspath"] += 1
            return orig_abspath(path)

        def counting_relpath(path, start=None):
            counts["relpath"] += 1
            return orig_relpath(path) if start is None else orig_relpath(path, start)

        def counting_norm(path_str: str) -> str:
            counts["norm_boundary"] += 1
            return orig_norm(path_str)

        sf = ScanFilter(base_dir=str(ws))
        with (
            patch.object(ScanFilter, "_load_sortifyignore_rules", counting_load),
            patch("os.path.abspath", side_effect=counting_abspath),
            patch("os.path.relpath", side_effect=counting_relpath),
            patch.object(scanner_mod, "_norm_boundary_path", side_effect=counting_norm),
        ):
            files = get_files_recursively(str(ws), scan_filter=sf)

        expected_count = len(leaf_dirs) * (files_per_leaf + 1)  # +1 for keep.ign
        assert len(files) == expected_count
        assert sf.diagnostics.to_dict()["sortifyignore"] == len(leaf_dirs)
        return (
            dir_count,
            counts["load_rules"],
            counts["abspath"],
            counts["relpath"],
            counts["norm_boundary"],
            len(files),
        )

    dirs_small, load_small, abs_small, rel_small, norm_small, count_small = measure(5)
    dirs_large, load_large, abs_large, rel_large, norm_large, count_large = measure(60)

    assert dirs_small == dirs_large
    # Calling _load_sortifyignore_rules must scale strictly with directory count, not file_count * depth.
    assert load_small <= dirs_small + 2
    assert load_large == load_small
    # Per-file loop must not add abspath, relpath, or _norm_boundary_path calls.
    # On Windows, snapshot_open_write_handles() returns None so has_open_write_handle
    # calls os.path.abspath once per non-ignored file.
    if sys.platform == "win32":
        assert abs_large - abs_small == count_large - count_small
    else:
        assert abs_large == abs_small
    assert rel_large == rel_small
    assert norm_large == norm_small


def test_recursive_scan_parity_with_standalone_check_path(tmp_path: Path) -> None:
    """get_files_recursively and ScanDiagnostics match standalone ScanFilter.check_path."""
    ws = tmp_path / "workspace"
    ws.mkdir()

    external_protected = tmp_path / "external_protected"
    external_protected.mkdir()
    ext_secret = external_protected / "secret.txt"
    ext_secret.write_text("top secret", encoding="utf-8")

    # Root .sortifyignore with unanchored, anchored, dir_only, and negation rules
    (ws / ".sortifyignore").write_text(
        "*.log\n!keep.log\n/root_only.txt\nbuild/\n",
        encoding="utf-8",
    )

    # Normal files and root-level ignore cases
    (ws / "readme.txt").write_text("ok", encoding="utf-8")
    (ws / "debug.log").write_text("ignored", encoding="utf-8")
    (ws / "keep.log").write_text("negated", encoding="utf-8")
    (ws / "root_only.txt").write_text("anchored ignored", encoding="utf-8")
    # File named 'build' must NOT be ignored by dir-only rule 'build/'
    (ws / "build").write_text("file named build", encoding="utf-8")

    # Ignored extensions and transient locks
    (ws / "draft.tmp").write_text("tmp", encoding="utf-8")
    (ws / "custom.myext").write_text("custom ext", encoding="utf-8")
    (ws / "~$report.docx").write_text("office lock", encoding="utf-8")
    (ws / ".~lock.sheet.ods#").write_text("lo lock", encoding="utf-8")

    # Active-write companions (download sidecar, office lock target, zero-byte stem sidecar)
    (ws / "video.mp4").write_text("partial", encoding="utf-8")
    (ws / "video.mp4.part").write_text("part", encoding="utf-8")
    (ws / "report.docx").write_text("open in word", encoding="utf-8")
    (ws / "zero_dl.pdf").write_bytes(b"")
    (ws / "zero_dl.123.crdownload").write_text("dl", encoding="utf-8")

    # Hidden file
    (ws / ".hidden_note.txt").write_text("hidden", encoding="utf-8")

    # Protected subdirectory (relative name)
    prot_dir = ws / "Vault"
    prot_dir.mkdir()
    (prot_dir / "keys.txt").write_text("protected", encoding="utf-8")

    # Dir-only ignored subdirectory
    build_dir = ws / "sub" / "build"
    build_dir.mkdir(parents=True)
    (build_dir / "artifact.o").write_text("obj", encoding="utf-8")

    # Nested .sortifyignore with overrides
    nested = ws / "sub" / "nested"
    nested.mkdir(parents=True)
    (ws / "sub" / ".sortifyignore").write_text(
        "*.bak\n!nested_keep.bak\n", encoding="utf-8"
    )
    (nested / ".sortifyignore").write_text(
        "*.local\n!override.local\n", encoding="utf-8"
    )
    # Anchored /root_only.txt from root must NOT ignore sub/nested/root_only.txt
    (nested / "root_only.txt").write_text("not root", encoding="utf-8")
    (nested / "old.bak").write_text("ignored bak", encoding="utf-8")
    (nested / "nested_keep.bak").write_text("negated bak", encoding="utf-8")
    (nested / "drop.local").write_text("ignored local", encoding="utf-8")
    (nested / "override.local").write_text("negated local", encoding="utf-8")
    (nested / "deep.log").write_text("ignored by root", encoding="utf-8")
    (nested / "keep.log").write_text("negated by root", encoding="utf-8")

    # Symlinks (when supported by OS/permissions)
    has_symlinks = _can_create_symlink(tmp_path)
    if has_symlinks:
        outside_ok = tmp_path / "outside_ok.txt"
        outside_ok.write_text("ok", encoding="utf-8")
        os.symlink(outside_ok, ws / "good_link.txt")
        os.symlink(ext_secret, ws / "link_to_protected.txt")
        fake_app = tmp_path / "Tool.app"
        fake_app.mkdir()
        os.symlink(fake_app, ws / "ToolLink.app")

    protected = [str(external_protected), "Vault"]
    ignored_exts = [".tmp", ".part", ".crdownload", ".myext"]
    recursive_filter = ScanFilter(
        base_dir=str(ws),
        protected_paths=protected,
        ignored_extensions=ignored_exts,
    )
    standalone_filter = ScanFilter(
        base_dir=str(ws),
        protected_paths=protected,
        ignored_extensions=ignored_exts,
    )

    scanned = get_files_recursively(str(ws), scan_filter=recursive_filter)
    scanned_set = set(scanned)
    diag = recursive_filter.diagnostics.to_dict()

    # Every file returned by get_files_recursively must pass standalone check_path
    for rel in scanned:
        abs_p = os.path.join(str(ws), rel)
        assert standalone_filter.check_path(abs_p, base_dir=str(ws)) is None, (
            f"Recursive scan returned {rel!r} but standalone check_path excluded it"
        )

    # Every non-meta file in the workspace must agree between recursive scan and standalone check_path
    for dirpath, _dirnames, filenames in os.walk(ws):
        for fname in filenames:
            if fname == ".sortifyignore":
                continue
            full_p = os.path.join(dirpath, fname)
            rel_p = os.path.relpath(full_p, str(ws))
            reason = standalone_filter.check_path(full_p, base_dir=str(ws))
            if rel_p in scanned_set:
                assert reason is None, f"Unexpectedly included {rel_p}: {reason}"
            else:
                assert reason is not None, (
                    f"Recursive scan missed {rel_p} which standalone check_path allowed"
                )

    assert "readme.txt" in scanned_set
    assert "keep.log" in scanned_set
    assert "build" in scanned_set
    assert os.path.join("sub", "nested", "root_only.txt") in scanned_set
    assert os.path.join("sub", "nested", "nested_keep.bak") in scanned_set
    assert os.path.join("sub", "nested", "override.local") in scanned_set
    assert os.path.join("sub", "nested", "keep.log") in scanned_set

    assert diag["active_write"] == 3  # video.mp4, report.docx, zero_dl.pdf
    assert (
        diag["ignored_extension"] == 4
    )  # draft.tmp, custom.myext, video.mp4.part, zero_dl.123.crdownload
    assert (
        diag["transient_lock"] == 1
    )  # ~$report.docx (.~lock.sheet.ods# is hidden first)
    assert diag["hidden"] == 2  # .hidden_note.txt, .~lock.sheet.ods#
    assert (
        diag["sortifyignore"] == 6
    )  # debug.log, root_only.txt, sub/build/, old.bak, drop.local, deep.log
    if has_symlinks:
        assert "good_link.txt" in scanned_set
        assert "link_to_protected.txt" not in scanned_set
        assert "ToolLink.app" not in scanned_set
        link_info = LinkManager.get_link_info(os.path.join(str(ws), "good_link.txt"))
        assert link_info is not None and link_info["type"] == "symlink"
        assert diag["protected"] == 2  # Vault dir + link_to_protected.txt
        assert diag["app_bundle"] == 1  # ToolLink.app
    else:
        assert diag["protected"] == 1  # Vault dir


def test_non_empty_rel_path_inherits_ancestor_sortifyignore_and_protected(
    tmp_path: Path,
) -> None:
    """Scanning a non-empty rel_path validates ancestors once and inherits active .sortifyignore rules."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / ".sortifyignore").write_text("*.rootign\n!keep.rootign\n", encoding="utf-8")

    lvl1 = ws / "lvl1"
    lvl1.mkdir()
    (lvl1 / ".sortifyignore").write_text("*.l1ign\n", encoding="utf-8")

    lvl2 = lvl1 / "lvl2"
    lvl2.mkdir()
    (lvl2 / ".sortifyignore").write_text("*.l2ign\n!keep.l2ign\n", encoding="utf-8")

    (lvl2 / "ok.txt").write_text("ok", encoding="utf-8")
    (lvl2 / "drop.rootign").write_text("x", encoding="utf-8")
    (lvl2 / "keep.rootign").write_text("x", encoding="utf-8")
    (lvl2 / "drop.l1ign").write_text("x", encoding="utf-8")
    (lvl2 / "drop.l2ign").write_text("x", encoding="utf-8")
    (lvl2 / "keep.l2ign").write_text("x", encoding="utf-8")

    child = lvl2 / "child"
    child.mkdir()
    (child / "child_ok.txt").write_text("ok", encoding="utf-8")
    (child / "child_drop.l1ign").write_text("x", encoding="utf-8")

    sf = ScanFilter(base_dir=str(ws))
    standalone = ScanFilter(base_dir=str(ws))
    rel_entry = os.path.join("lvl1", "lvl2")

    load_calls = 0
    orig_load = ScanFilter._load_sortifyignore_rules

    def counting_load(self: ScanFilter, *args, **kwargs):
        nonlocal load_calls
        load_calls += 1
        return orig_load(self, *args, **kwargs)

    with patch.object(ScanFilter, "_load_sortifyignore_rules", counting_load):
        scanned = get_files_recursively(str(ws), rel_path=rel_entry, scan_filter=sf)

    scanned_set = set(scanned)
    expected = {
        os.path.join("lvl1", "lvl2", "ok.txt"),
        os.path.join("lvl1", "lvl2", "keep.rootign"),
        os.path.join("lvl1", "lvl2", "keep.l2ign"),
        os.path.join("lvl1", "lvl2", "child", "child_ok.txt"),
    }
    assert scanned_set == expected

    for dirpath, _dirnames, filenames in os.walk(lvl2):
        for fname in filenames:
            if fname == ".sortifyignore":
                continue
            full_p = os.path.join(dirpath, fname)
            rel_p = os.path.relpath(full_p, str(ws))
            reason = standalone.check_path(full_p, base_dir=str(ws))
            assert (rel_p in scanned_set) == (reason is None)

    assert sf.diagnostics.to_dict()["sortifyignore"] == 4
    # Root + lvl1 (during target check + context init) + lvl2 + child: bounded by directory count
    assert load_calls <= 8


def test_recursive_scan_bypasses_open_write_snapshot_when_patched(
    tmp_path: Path,
) -> None:
    """Monkeypatched has_open_write_handle skips snapshot_open_write_handles during recursive scan."""
    ws = tmp_path / "patched_write"
    ws.mkdir()
    busy = ws / "busy.bin"
    busy.write_text("writing", encoding="utf-8")
    ready = ws / "ready.bin"
    ready.write_text("done", encoding="utf-8")

    sf = ScanFilter(base_dir=str(ws))
    busy_abs = os.path.abspath(str(busy))

    def fake_has_open_write(path: str) -> bool:
        return os.path.abspath(path) == busy_abs

    with (
        patch(
            "app.core.resilient_file_ops.snapshot_open_write_handles",
            side_effect=AssertionError("snapshot must not be called when patched"),
        ),
        patch(
            "app.core.resilient_file_ops.has_open_write_handle",
            side_effect=fake_has_open_write,
        ) as mock_probe,
    ):
        files = get_files_recursively(str(ws), scan_filter=sf)

    assert files == ["ready.bin"]
    assert sf.diagnostics.to_dict()["active_write"] == 1
    assert mock_probe.call_count == 2


def test_recursive_scan_protected_paths_realpath_aliasing(tmp_path: Path) -> None:
    """Protected paths still block aliased directories when scanning via a symlinked root."""
    if not _can_create_symlink(tmp_path):
        pytest.skip("Symlinks not supported in this environment")

    real_ws = tmp_path / "real_workspace"
    real_ws.mkdir()
    secret_dir = real_ws / "Secret"
    secret_dir.mkdir()
    (secret_dir / "private.txt").write_text("secret", encoding="utf-8")
    (real_ws / "public.txt").write_text("public", encoding="utf-8")

    link_ws = tmp_path / "link_workspace"
    os.symlink(real_ws, link_ws)

    sf = ScanFilter(base_dir=str(link_ws), protected_paths=[str(secret_dir)])
    files = get_files_recursively(str(link_ws), scan_filter=sf)

    assert files == ["public.txt"]
    assert sf.diagnostics.to_dict()["protected"] == 1
