"""End-to-end tests for unified scan guards, categorized diagnostics, and SettingsModal filter controls."""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from textual.widgets import Input, Switch, Tree

from app.config import AppSettings, Settings
from app.core.daemon import ContinuousWatchdogDaemon
from app.core.db_conn import clear_connection_cache
from app.core.mover import execute_moves
from app.core.pipeline import validate_drop_paths
from app.core.scanner import ScanFilter, get_files_recursively
from app.core.session import AppSession
from app.main import SortifyArgumentParser, main
from app.ui.modals.drop_zone import DropZoneModal
from app.ui.modals.edit import DirectorySelectModal
from app.ui.modals.settings import SettingsModal
from app.ui.tui import AutoSorterTUI

pytestmark = pytest.mark.xdist_group(name="tui_scan_daemon")


def _invoke_cli_inproc(
    argv: list[str],
    *,
    cwd: Path,
    app_dir: Path,
    keys_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[int, str, str]:
    """Invoke ``app.main.main()`` in-process with isolated app/keyring paths."""
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")
    monkeypatch.setenv("SMOKE_TEST", "0")
    monkeypatch.setattr("sys.argv", ["smart-autosorter", *argv])
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    SortifyArgumentParser._active_cli_args = None
    setattr(AppSettings, "_instance", None)

    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    exit_code = 0
    try:
        with (
            contextlib.redirect_stdout(stdout_buf),
            contextlib.redirect_stderr(stderr_buf),
        ):
            main()
    except SystemExit as exc:
        if exc.code is None:
            exit_code = 0
        elif isinstance(exc.code, int):
            exit_code = exc.code
        else:
            exit_code = 1
    finally:
        clear_connection_cache(only_current_and_inactive=False)
        setattr(AppSettings, "_instance", None)
        SortifyArgumentParser._active_cli_args = None

    return exit_code, stdout_buf.getvalue(), stderr_buf.getvalue()


def test_scan_filter_skips_active_writes_and_avoids_probing_dirs_and_symlinks(
    tmp_path: Path,
) -> None:
    """Req 1 & Guardrail 2: ScanFilter skips .part sidecars, ~$ locks, and open write handles without probing dirs/symlinks."""
    ws = tmp_path / "workspace"
    ws.mkdir()

    ready = ws / "invoice.pdf"
    ready.write_text("completed invoice")

    downloading = ws / "movie.mp4"
    downloading.write_text("partial video")
    (ws / "movie.mp4.part").write_text("downloading")

    office_doc = ws / "budget.docx"
    office_doc.write_text("spreadsheet")
    (ws / "~$budget.docx").write_text("lock")

    streaming = ws / "recording.mkv"
    streaming.write_text("initial chunk")

    subdir = ws / "Subfolder"
    subdir.mkdir()

    link_path = ws / "symlink_invoice.pdf"
    has_symlink = True
    try:
        os.symlink(ready, link_path)
    except OSError:
        if os.name == "nt":
            has_symlink = False
        else:
            raise

    probed_paths: list[str] = []

    def fake_open_write(path: str) -> bool:
        probed_paths.append(os.path.abspath(path))
        return os.path.abspath(path) == os.path.abspath(str(streaming))

    scan_filter = ScanFilter(base_dir=str(ws), max_depth=0)
    with patch(
        "app.core.resilient_file_ops.has_open_write_handle", side_effect=fake_open_write
    ):
        assert scan_filter.has_open_write_handle(str(subdir), base_dir=str(ws)) is False
        if has_symlink:
            assert (
                scan_filter.has_open_write_handle(str(link_path), base_dir=str(ws))
                is False
            )
        assert os.path.abspath(str(subdir)) not in probed_paths
        if has_symlink:
            assert os.path.abspath(str(link_path)) not in probed_paths

        files = get_files_recursively(str(ws), scan_filter=scan_filter)

    expected_files = (
        ["invoice.pdf", "symlink_invoice.pdf"] if has_symlink else ["invoice.pdf"]
    )
    assert sorted(files) == expected_files
    assert os.path.abspath(str(subdir)) not in probed_paths
    if has_symlink:
        assert os.path.abspath(str(link_path)) not in probed_paths
    diag = scan_filter.diagnostics.to_dict()
    assert diag["active_write"] == 3  # movie.mp4, budget.docx, recording.mkv
    assert diag["transient_lock"] == 1  # ~$budget.docx
    assert diag["ignored_extension"] == 1  # movie.mp4.part
    assert diag["protected"] == 0


def test_async_move_engine_rechecks_active_write_before_relocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Req 2: AsyncMoveEngine skips files that acquire a companion sidecar or open write handle before move."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_data"))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    ready = ws / "ready.txt"
    ready.write_text("safe to move")
    with_part = ws / "later_part.txt"
    with_part.write_text("became active via sidecar")
    (ws / "later_part.txt.part").write_text("sidecar")
    with_handle = ws / "later_handle.txt"
    with_handle.write_text("became active via handle")

    dest_dir = ws / "Documents"
    dest_dir.mkdir()

    plan: dict[str, Any] = {
        "Documents": {
            "ready.txt": {
                "__type__": "file",
                "relative_source": "ready.txt",
                "target_filename": "ready.txt",
            },
            "later_part.txt": {
                "__type__": "file",
                "relative_source": "later_part.txt",
                "target_filename": "later_part.txt",
            },
            "later_handle.txt": {
                "__type__": "file",
                "relative_source": "later_handle.txt",
                "target_filename": "later_handle.txt",
            },
        }
    }

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.PROTECTED_PATHS = []
    session = AppSession(settings, base_dir=str(ws))

    def fake_open_write(path: str) -> bool:
        return os.path.abspath(path) == os.path.abspath(str(with_handle))

    try:
        with patch(
            "app.core.resilient_file_ops.has_open_write_handle",
            side_effect=fake_open_write,
        ):
            result = execute_moves(
                str(ws),
                plan,
                session.db,
                session.history_manager,
                runtime_settings=settings,
            )
    finally:
        session.close()
        clear_connection_cache(only_current_and_inactive=False)

    assert result["real_move_count"] == 1
    assert (dest_dir / "ready.txt").exists()
    assert not ready.exists()
    assert with_part.exists()
    assert (ws / "later_part.txt.part").exists()
    assert with_handle.exists()


def test_daemon_scan_filtered_workspace_retains_steady_stat_active_writes(
    tmp_path: Path,
) -> None:
    """Req 3: ContinuousWatchdogDaemon skips files with companion locks or open write handles even with steady stat."""
    ws = tmp_path / "watched"
    ws.mkdir()

    safe_file = ws / "report.txt"
    safe_file.write_text("finished report")
    locked_file = ws / "draft.docx"
    locked_file.write_text("locked document")
    (ws / "~$draft.docx").write_text("office lock")
    stream_file = ws / "capture.mp4"
    stream_file.write_text("open stream")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.PROTECTED_PATHS = []
    settings.SCAN_MAX_DEPTH = 0
    daemon = ContinuousWatchdogDaemon(base_dir=str(ws), settings=settings)

    def fake_open_write(path: str) -> bool:
        return os.path.abspath(path) == os.path.abspath(str(stream_file))

    with patch(
        "app.core.resilient_file_ops.has_open_write_handle", side_effect=fake_open_write
    ):
        files = daemon._scan_filtered_workspace(resolve_paths=False)

    assert files == ["report.txt"]
    assert locked_file.exists()
    assert (ws / "~$draft.docx").exists()
    assert stream_file.exists()


def test_cli_sort_and_undo_latest_succeed_with_active_write_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 1 & 2: CLI sort skips active writes/locks and undo --latest exits 0 without hash mismatch."""
    ws = tmp_path / "downloads"
    ws.mkdir()
    app_dir = tmp_path / "app_data"
    keys_dir = tmp_path / "keys"

    ready = ws / "invoice_2026.pdf"
    ready.write_text("Quarterly invoice statement")

    part_target = ws / "archive.zip"
    part_target.write_text("partial zip")
    (ws / "archive.zip.part").write_text("part sidecar")

    lock_target = ws / "proposal.docx"
    lock_target.write_text("word document")
    (ws / "~$proposal.docx").write_text("office lock")

    stream_target = ws / "live_stream.pdf"
    stream_target.write_text("initial stream bytes")

    with open(stream_target, "a+", encoding="utf-8") as open_stream:
        rc_sort, _out_sort, err_sort = _invoke_cli_inproc(
            ["--decline-ai-consent", "sort", str(ws)],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
        assert rc_sort == 0, f"sort failed: {err_sort}"

        # Active files and sidecars must remain untouched in place
        assert part_target.exists()
        assert (ws / "archive.zip.part").exists()
        assert lock_target.exists()
        assert (ws / "~$proposal.docx").exists()
        assert stream_target.exists()

        # Continue writing to the open stream after sort completes
        open_stream.write("\nmore streamed bytes\n")
        open_stream.flush()

    rc_undo, _out_undo, err_undo = _invoke_cli_inproc(
        ["undo", "--latest", "--yes"],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert rc_undo == 0, f"undo --latest failed: {err_undo}"
    assert ready.exists()


def test_root_repository_blocked_across_picker_cli_sort_and_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 3 & Req 4/5/6: DirectorySelectModal, sort, and drop block Git/Python roots when PROTECT_PROJECT_DIRS=True."""
    git_repo = tmp_path / "my_git_repo"
    git_repo.mkdir()
    (git_repo / ".git").mkdir()
    (git_repo / "README.md").write_text("# Repo")

    py_repo = tmp_path / "my_py_repo"
    py_repo.mkdir()
    (py_repo / "pyproject.toml").write_text("[project]\nname='demo'\n")
    (py_repo / "main.py").write_text("print('hi')\n")

    settings_on = Settings(PROTECTED_PATHS=[], PROTECT_PROJECT_DIRS=True)
    settings_off = Settings(PROTECTED_PATHS=[], PROTECT_PROJECT_DIRS=False)

    # DirectorySelectModal blocks both when enabled and allows when disabled
    git_err = DirectorySelectModal._validate_directory_path(
        str(git_repo), settings=settings_on
    )
    py_err = DirectorySelectModal._validate_directory_path(
        str(py_repo), settings=settings_on
    )
    assert git_err is not None and "PROTECT_PROJECT_DIRS" in git_err
    assert py_err is not None and "PROTECT_PROJECT_DIRS" in py_err
    assert (
        DirectorySelectModal._validate_directory_path(
            str(git_repo), settings=settings_off
        )
        is None
    )

    # validate_drop_paths blocks repository roots with detail='project_dir'
    valid, issues = validate_drop_paths(
        [str(git_repo), str(py_repo)], settings=settings_on
    )
    assert valid == []
    assert [i.detail for i in issues] == ["project_dir", "project_dir"]

    # CLI sort blocks Python/Git root
    app_dir = tmp_path / "app_data"
    keys_dir = tmp_path / "keys"
    rc_sort, out_sort, err_sort = _invoke_cli_inproc(
        ["sort", str(py_repo), "--dry-run"],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert rc_sort == 1
    assert "protected code repository" in (out_sort + err_sort).lower()

    # CLI drop blocks Git root
    rc_drop, out_drop, err_drop = _invoke_cli_inproc(
        ["drop", str(git_repo), "--dry-run"],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert rc_drop == 1
    assert "code repository" in (out_drop + err_drop).lower()


def test_drop_zone_modal_blocks_active_writes_and_repo_roots(tmp_path: Path) -> None:
    """AC 1 & Req 5: DropZoneModal marks active writes, packages, and repo roots as BLOCKED instead of Ready."""
    ws = tmp_path / "ws"
    ws.mkdir()

    active_file = ws / "report.pdf"
    active_file.write_text("partial pdf")
    (ws / "report.pdf.part").write_text("downloading")

    repo_dir = ws / "demo_repo"
    repo_dir.mkdir()
    (repo_dir / "pyproject.toml").write_text("[project]\nname='demo'\n")

    pkg_dir = ws / "Notes.rtfd"
    pkg_dir.mkdir()
    (pkg_dir / "TXT.rtf").write_text("rich text")

    flat_key = ws / "Slides.key"
    flat_key.write_text("single-file keynote archive")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.PROTECTED_PATHS = []
    settings.PROTECT_PROJECT_DIRS = True

    modal = DropZoneModal(settings=settings)
    modal.staged_items = []

    async def _run() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)
        async with app.run_test(size=(120, 40)) as pilot:
            app.push_screen(modal)
            await pilot.pause()
            await pilot.pause()

            modal.stage_paths(f"{active_file} {repo_dir} {pkg_dir} {flat_key}")
            await pilot.pause()

    asyncio.run(_run())

    by_name = {item["filename"]: item for item in modal.staged_items}
    assert by_name["report.pdf"]["status"] == "BLOCKED"
    assert by_name["report.pdf"]["block_reason"] == "active_write"
    assert by_name["demo_repo"]["status"] == "BLOCKED"
    assert by_name["demo_repo"]["block_reason"] == "project_dir"
    assert by_name["Notes.rtfd"]["status"] == "BLOCKED"
    assert by_name["Notes.rtfd"]["block_reason"] == "package_bundle"
    assert by_name["Slides.key"]["status"] == "Ready"


def test_categorized_diagnostics_zero_protected_and_plan_tree_rendering(
    tmp_path: Path,
) -> None:
    """AC 4 & Req 7: Notes.rtfd, Deck.key package, sub_repo/.git, and .sortifyignore report 0 protected paths."""
    ws = tmp_path / "mixed"
    ws.mkdir()

    rtfd = ws / "Notes.rtfd"
    rtfd.mkdir()
    (rtfd / "TXT.rtf").write_text("rtf")

    key_pkg = ws / "Deck.key"
    key_pkg.mkdir()
    (key_pkg / "index.apxl").write_text("<xml/>")

    sub_repo = ws / "sub_repo"
    sub_repo.mkdir()
    (sub_repo / ".git").mkdir()
    (sub_repo / "app.py").write_text("pass")

    (ws / ".sortifyignore").write_text("ignored_secret.txt\n")
    (ws / "ignored_secret.txt").write_text("secret")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.PROTECTED_PATHS = []
    settings.PROTECT_PROJECT_DIRS = True
    settings.RESPECT_SORTIFYIGNORE = True
    settings.SCAN_MAX_DEPTH = 0

    scan_filter = ScanFilter.from_settings(settings=settings, base_dir=str(ws))
    files = get_files_recursively(str(ws), scan_filter=scan_filter)
    assert files == []

    diag = scan_filter.diagnostics.to_dict()
    assert diag["protected"] == 0
    assert diag["package_bundle"] == 2
    assert diag["project_dir"] == 1
    assert diag["sortifyignore"] == 1
    # Guardrail 4: preserve legacy keys alongside new category keys
    for key in (
        "max_depth",
        "ignored_extension",
        "transient_lock",
        "active_write",
        "hidden",
        "protected",
        "app_bundle",
        "package_bundle",
        "project_dir",
        "ignored_dir",
        "sortifyignore",
        "quarantine",
        "total_excluded",
        "effective_max_depth",
        "samples",
    ):
        assert key in diag

    async def _run_tui() -> list[str]:
        app = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)
        async with app.run_test(size=(120, 40)) as pilot:
            app.action_scan_directory()
            await pilot.pause(0.05)
            for _ in range(200):
                active = [
                    w
                    for w in list(app.workers)
                    if w.name
                    in {
                        "run_scan_worker",
                        "run_execute_worker",
                        "run_validation_worker",
                    }
                    and not w.is_finished
                ]
                if not active and app._running_pipeline_worker() is None:
                    break
                for w in active:
                    await w.wait()
                await pilot.pause(0.05)
            await pilot.pause(0.05)
            tree = app.query_one("#plan-tree", Tree)
            return [str(child.label) for child in tree.root.children]

    labels = asyncio.run(_run_tui())
    joined = "\n".join(labels)
    assert "Skipped by scan filters:" in joined
    assert "2 macOS document packages" in joined
    assert "1 code repository" in joined
    assert "1 .sortifyignore rule" in joined
    assert "protected path" not in joined


def test_settings_modal_loads_validates_and_saves_filter_controls(
    tmp_path: Path,
) -> None:
    """AC 5 & Req 9: SettingsModal loads, validates, and saves PROTECT_PROJECT_DIRS, RESPECT_SORTIFYIGNORE, and IGNORED_DIRS."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.IGNORED_DIRS = ["vendor/", "build*/"]
    settings.PROTECT_PROJECT_DIRS = True
    settings.RESPECT_SORTIFYIGNORE = True

    results: list[dict[str, Any] | None] = []
    modal = SettingsModal(settings)

    async def _run() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(120, 48)) as pilot:
            app.push_screen(modal, results.append)
            await pilot.pause()
            await pilot.pause()

            inp_ignored = modal.query_one("#input-ignored-dirs", Input)
            sw_proj = modal.query_one("#switch-protect-project-dirs", Switch)
            sw_ignore = modal.query_one("#switch-respect-sortifyignore", Switch)

            assert inp_ignored.value == "vendor/, build*/"
            assert sw_proj.value is True
            assert sw_ignore.value is True

            # Invalid IGNORED_DIRS (absolute path) must fail validation and not dismiss
            inp_ignored.value = "/etc/passwd"
            modal.action_save()
            await pilot.pause()
            assert results == []

            # Valid update should save cleanly
            inp_ignored.value = "dist/, *.egg-info"
            sw_proj.value = False
            sw_ignore.value = False
            modal.action_save()
            await pilot.pause()

    asyncio.run(_run())

    assert len(results) == 1
    saved = results[0]
    assert saved is not None
    assert saved["IGNORED_DIRS"] == ["dist/", "*.egg-info"]
    assert saved["PROTECT_PROJECT_DIRS"] is False
    assert saved["RESPECT_SORTIFYIGNORE"] is False


def test_handle_drop_command_and_docs_distinguish_bundles_packages_and_locks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 6 & Req 8: handle_drop_command and docs/troubleshooting.md distinguish .app, document packages, and transient locks."""
    app_bundle = tmp_path / "Calculator.app"
    app_bundle.mkdir()
    (app_bundle / "Info.plist").write_text("<plist/>")

    rtfd_pkg = tmp_path / "Notes.rtfd"
    rtfd_pkg.mkdir()
    (rtfd_pkg / "TXT.rtf").write_text("notes")

    lock_file = tmp_path / "~$budget.docx"
    lock_file.write_text("lock")

    app_dir = tmp_path / "app_data"
    keys_dir = tmp_path / "keys"

    rc_app, out_app, err_app = _invoke_cli_inproc(
        ["drop", str(app_bundle), "--dry-run"],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert rc_app == 1
    assert "Application bundle" in (out_app + err_app)

    rc_pkg, out_pkg, err_pkg = _invoke_cli_inproc(
        ["drop", str(rtfd_pkg), "--dry-run"],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert rc_pkg == 1
    assert "macOS document package" in (out_pkg + err_pkg)
    assert "Application bundle" not in (out_pkg + err_pkg)

    rc_lock, out_lock, err_lock = _invoke_cli_inproc(
        ["drop", str(lock_file), "--dry-run"],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert rc_lock == 1
    assert "Transient lock file" in (out_lock + err_lock)

    troubleshooting = (
        Path(__file__).resolve().parent.parent / "docs" / "troubleshooting.md"
    ).read_text(encoding="utf-8")
    assert "Application bundle blocked" in troubleshooting
    assert "macOS document package blocked" in troubleshooting
    assert "Transient lock file" in troubleshooting
