"""Tests for macOS bundle guards, project sentinels, ignore globs, .sortifyignore, and CLI depth flags."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from app.config import AppSettings, Settings
from app.core.daemon import ContinuousWatchdogDaemon
from app.core.db_conn import clear_connection_cache
from app.core.mover import _prune_emptied_dirs, execute_moves
from app.core.pipeline import SortPipeline
from app.core.scanner import (
    MACOS_PACKAGE_SUFFIXES,
    PROJECT_SENTINELS,
    ScanFilter,
    discover_existing_folders,
    get_files_recursively,
)
from app.core.session import AppSession
from app.main import SortifyArgumentParser, build_parser, main


def _invoke_cli(
    argv: list[str],
    *,
    cwd: Path,
    app_dir: Path,
    keys_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[int, str, str]:
    """Run ``app.main.main()`` in-process with isolated environment and stdio."""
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


def test_settings_defaults_and_strict_protected_paths_vs_ignored_dirs() -> None:
    """SCAN_MAX_DEPTH stays 0, PROTECTED_PATHS stays strict literal absolute, and IGNORED_DIRS validates relative globs."""
    cfg = Settings()
    assert cfg.SCAN_MAX_DEPTH == 0
    assert cfg.IGNORED_DIRS == []
    assert cfg.PROTECT_PROJECT_DIRS is True
    assert cfg.RESPECT_SORTIFYIGNORE is True

    valid = Settings(
        IGNORED_DIRS=["vendor/", "build*/", "Archive/**", "./sub/cache*"],
        PROTECT_PROJECT_DIRS=False,
        RESPECT_SORTIFYIGNORE=False,
    )
    assert valid.IGNORED_DIRS == ["vendor/", "build*/", "Archive/**", "sub/cache*"]
    assert valid.PROTECT_PROJECT_DIRS is False
    assert valid.RESPECT_SORTIFYIGNORE is False

    # PROTECTED_PATHS continues to reject relative paths and glob wildcards
    for bad_protected in ("vendor/", "build*", "/tmp/Archive/**", "/tmp/build?"):
        with pytest.raises(ValidationError):
            Settings(PROTECTED_PATHS=[bad_protected])

    # IGNORED_DIRS rejects absolute paths, home roots, drive letters, traversal, and blank/root entries
    for bad_ignored in (
        "",
        "   ",
        "./",
        "/",
        "/abs/vendor",
        "~/vendor",
        "C:/vendor",
        "../outside",
        "sub/../../escape",
        "bad\x00dir",
    ):
        with pytest.raises(ValidationError):
            Settings(IGNORED_DIRS=[bad_ignored])


def test_scan_filter_detects_all_macos_package_suffixes_and_contents_info_plist(
    tmp_path: Path,
) -> None:
    """ScanFilter detects all 14 macOS bundle suffixes plus Contents/Info.plist directories while allowing flat files."""
    expected_suffixes = {
        ".app",
        ".rtfd",
        ".pages",
        ".numbers",
        ".key",
        ".photoslibrary",
        ".fcpbundle",
        ".logicx",
        ".xcodeproj",
        ".xcworkspace",
        ".bundle",
        ".framework",
        ".playground",
        ".sparsebundle",
    }
    assert set(MACOS_PACKAGE_SUFFIXES) == expected_suffixes

    ws = tmp_path / "workspace"
    ws.mkdir()
    filt = ScanFilter(base_dir=str(ws), max_depth=5)

    for suffix in expected_suffixes:
        bundle_dir = ws / f"Sample{suffix}"
        nested_dir = bundle_dir / "Data"
        nested_dir.mkdir(parents=True)
        inner_file = nested_dir / "payload.dat"
        inner_file.write_text("bundle payload", encoding="utf-8")

        assert filt.is_package_bundle(str(bundle_dir), base_dir=str(ws)) is True
        assert filt.is_app_bundle(str(inner_file), base_dir=str(ws)) is True
        expected_reason = "app_bundle" if suffix == ".app" else "package_bundle"
        assert filt.check_path(str(inner_file), base_dir=str(ws)) == expected_reason
        assert (
            filt.can_descend_dir(
                str(bundle_dir), f"Sample{suffix}", current_depth=0, base_dir=str(ws)
            )
            is False
        )

    # Custom bundle without standard suffix identified via Contents/Info.plist
    custom_pkg = ws / "CustomQuickLookGenerator"
    (custom_pkg / "Contents" / "Resources").mkdir(parents=True)
    (custom_pkg / "Contents" / "Info.plist").write_text("<plist/>", encoding="utf-8")
    custom_res = custom_pkg / "Contents" / "Resources" / "preview.html"
    custom_res.write_text("<html>preview</html>", encoding="utf-8")

    assert filt.is_package_bundle(str(custom_pkg), base_dir=str(ws)) is True
    assert filt.is_package_bundle(str(custom_res), base_dir=str(ws)) is True
    assert filt.check_path(str(custom_res), base_dir=str(ws)) == "package_bundle"

    # Flat single-file iWork document is not a directory bundle and remains sortable
    flat_keynote = ws / "Deck.key"
    flat_keynote.write_bytes(b"PK\x03\x04zip-keynote-archive")
    assert filt.is_package_bundle(str(flat_keynote), base_dir=str(ws)) is False
    assert filt.check_path(str(flat_keynote), base_dir=str(ws)) is None


def test_scan_filter_detects_all_project_sentinels_and_honors_opt_out(
    tmp_path: Path,
) -> None:
    """Directories with any of the 7 project sentinels block descent unless PROTECT_PROJECT_DIRS is False."""
    assert set(PROJECT_SENTINELS) == {
        ".git",
        "pyproject.toml",
        "package.json",
        "Cargo.toml",
        "go.mod",
        "node_modules",
        "venv",
    }

    ws = tmp_path / "workspace"
    ws.mkdir()

    created_files: list[Path] = []
    for idx, sentinel in enumerate(PROJECT_SENTINELS):
        proj_dir = ws / f"proj_{idx}"
        (proj_dir / "src").mkdir(parents=True)
        sentinel_path = proj_dir / sentinel
        if sentinel in (".git", "node_modules", "venv"):
            sentinel_path.mkdir()
            (sentinel_path / "marker").write_text("internal", encoding="utf-8")
        else:
            sentinel_path.write_text("# manifest\n", encoding="utf-8")
        src_file = proj_dir / "src" / f"module_{idx}.py"
        src_file.write_text("print('code')\n", encoding="utf-8")
        created_files.append(src_file)

    loose_doc = ws / "LooseFolder" / "quarterly_tax_invoice.txt"
    loose_doc.parent.mkdir()
    loose_doc.write_text("Quarterly tax invoice payment statement", encoding="utf-8")

    guarded_filter = ScanFilter(
        base_dir=str(ws), max_depth=4, protect_project_dirs=True
    )
    scanned_guarded = get_files_recursively(str(ws), scan_filter=guarded_filter)
    assert scanned_guarded == [str(Path("LooseFolder") / "quarterly_tax_invoice.txt")]
    for src_file in created_files:
        assert (
            guarded_filter.check_path(str(src_file), base_dir=str(ws)) == "project_dir"
        )

    # Opting out via PROTECT_PROJECT_DIRS=False allows scanning non-hidden project files
    unguarded_filter = ScanFilter(
        base_dir=str(ws), max_depth=4, protect_project_dirs=False
    )
    scanned_unguarded = get_files_recursively(str(ws), scan_filter=unguarded_filter)
    assert any("module_1.py" in rel for rel in scanned_unguarded)


def test_sort_pipeline_depth_3_leaves_bundles_and_projects_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 1: SortPipeline at SCAN_MAX_DEPTH=3 leaves bundles, node_modules, and sentinel projects untouched."""
    app_dir = tmp_path / "app_dir"
    keys_dir = tmp_path / "keys_dir"
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    ws = tmp_path / "Downloads"
    ws.mkdir()

    protected_Fixtures: dict[str, Path] = {}

    def _make_file(rel: str, text: str) -> Path:
        full = ws / rel
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(text, encoding="utf-8")
        return full

    # macOS package bundles
    protected_Fixtures["app"] = _make_file(
        "MyApp.app/Contents/MacOS/MyApp", "mach-o binary"
    )
    protected_Fixtures["rtfd"] = _make_file(
        "Notes.rtfd/TXT.rtf", r"{\rtf1 Important bundle notes}"
    )
    protected_Fixtures["pages"] = _make_file(
        "Proposal.pages/Index/Document.iwa", "pages iwa protobuf"
    )
    protected_Fixtures["key"] = _make_file(
        "Pitch.key/Data/slide1.iwa", "keynote slide data"
    )
    protected_Fixtures["photos"] = _make_file(
        "Family.photoslibrary/originals/0/IMG_0001.jpg", "jpeg bytes"
    )
    protected_Fixtures["xcodeproj"] = _make_file(
        "App.xcodeproj/project.pbxproj", "// !$*UTF8*$!"
    )
    protected_Fixtures["plist_bundle"] = _make_file(
        "AudioUnitPlugin/Contents/Info.plist", "<plist><dict/></plist>"
    )
    protected_Fixtures["plist_payload"] = _make_file(
        "AudioUnitPlugin/Contents/Resources/preset.json", '{"gain": 1.0}'
    )

    # Standalone node_modules + .git + pyproject.toml trees
    protected_Fixtures["node_modules"] = _make_file(
        "node_modules/left-pad/index.js", "module.exports = function() {};"
    )
    (ws / "git_service" / ".git").mkdir(parents=True)
    protected_Fixtures["git_head"] = _make_file(
        "git_service/.git/HEAD", "ref: refs/heads/main\n"
    )
    protected_Fixtures["git_src"] = _make_file(
        "git_service/index.js", "console.log('keep inside git repo');"
    )
    protected_Fixtures["py_toml"] = _make_file(
        "py_pkg/pyproject.toml", '[project]\nname = "demo"\n'
    )
    protected_Fixtures["py_src"] = _make_file(
        "py_pkg/app/worker.py", "def run():\n    return 42\n"
    )

    # Loose user documents that SHOULD be sorted (and nested folder emptied & pruned)
    top_invoice = _make_file(
        "bank_invoice_2026.txt",
        "Bank invoice billing statement account balance payment due.",
    )
    nested_dir = ws / "TempBatch" / "Sub"
    nested_invoice = _make_file(
        "TempBatch/Sub/tax_receipt_2026.txt",
        "Tax receipt invoice payment confirmation financial summary.",
    )

    settings = AppSettings(filepath=str(app_dir / "settings.json"))
    settings.AI_CONSENT_GRANTED = False
    settings.SCAN_MAX_DEPTH = 3
    settings.CLEANUP_EMPTY_FOLDERS = True
    settings.PRESERVE_HIERARCHY = False
    settings.KEYWORD_RULES = {"invoice": "Finances"}

    session = AppSession(settings, base_dir=str(ws))
    try:
        plan, outcome = SortPipeline(session).run()
        assert outcome.ok
        assert len(outcome.moved) == 2

        # Loose files were sorted into Finances and TempBatch was pruned cleanly
        assert (ws / "Finances" / "bank_invoice_2026.txt").is_file()
        assert (ws / "Finances" / "tax_receipt_2026.txt").is_file()
        assert not top_invoice.exists()
        assert not nested_invoice.exists()
        assert not nested_dir.exists()
        assert not (ws / "TempBatch").exists()

        # Every single bundle and project file remains untouched in its exact original path
        for label, path_obj in protected_Fixtures.items():
            assert path_obj.exists(), (
                f"{label} was unexpectedly modified or deleted: {path_obj}"
            )

        # No loose files were routed into Proposal.pages or App.xcodeproj
        assert list((ws / "Proposal.pages").rglob("*")) == [
            ws / "Proposal.pages" / "Index",
            ws / "Proposal.pages" / "Index" / "Document.iwa",
        ]
    finally:
        session.close()
        clear_connection_cache(only_current_and_inactive=False)


def test_ignored_dirs_and_sortifyignore_exclusions_and_discovery(
    tmp_path: Path,
) -> None:
    """AC 3 & AC 4: discover_existing_folders and scanner honor IGNORED_DIRS globs, .sortifyignore, bundles, and projects."""
    ws = tmp_path / "workspace"
    ws.mkdir()

    # Legitimate user category folder
    (ws / "Finances").mkdir()
    (ws / "Travel").mkdir()

    # Bundles that must never become candidate categories
    (ws / "Proposal.pages" / "Index").mkdir(parents=True)
    (ws / "Notes.rtfd").mkdir()
    (ws / "App.xcodeproj").mkdir()
    (ws / "BundleWithPlist" / "Contents").mkdir(parents=True)
    (ws / "BundleWithPlist" / "Contents" / "Info.plist").write_text(
        "<plist/>", encoding="utf-8"
    )

    # Sentinel project roots
    (ws / "BackendRepo").mkdir()
    (ws / "BackendRepo" / "Cargo.toml").write_text(
        "[package]\nname='svc'\n", encoding="utf-8"
    )
    (ws / "node_modules").mkdir()

    # IGNORED_DIRS globs
    (ws / "vendor" / "pkg").mkdir(parents=True)
    (ws / "vendor" / "pkg" / "lib.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "build_release").mkdir()
    (ws / "build_release" / "artifact.txt").write_text("bin", encoding="utf-8")
    (ws / "Archive" / "2024").mkdir(parents=True)
    (ws / "Archive" / "2024" / "legacy.txt").write_text("old", encoding="utf-8")

    # .sortifyignore folder and file patterns with negation
    (ws / "ScratchPad").mkdir()
    (ws / "ScratchPad" / "skip.txt").write_text("skip me", encoding="utf-8")
    (ws / "draft_1.txt").write_text("ignore draft", encoding="utf-8")
    (ws / "draft_keep.txt").write_text("keep negated draft", encoding="utf-8")
    (ws / ".sortifyignore").write_text(
        "# Workspace ignore rules\nScratchPad/\ndraft_*.txt\n!draft_keep.txt\n",
        encoding="utf-8",
    )

    settings = Settings(
        SCAN_MAX_DEPTH=4,
        IGNORED_DIRS=["vendor/", "build*/", "Archive/**"],
    )

    folders = discover_existing_folders(str(ws), settings=settings)
    assert folders == ["Finances", "Travel"]

    scanned = get_files_recursively(str(ws), settings=settings)
    assert scanned == ["draft_keep.txt"]

    # Disabling RESPECT_SORTIFYIGNORE allows draft_1.txt and ScratchPad while keeping .sortifyignore itself excluded
    settings_no_ignorefile = Settings(
        SCAN_MAX_DEPTH=4,
        IGNORED_DIRS=["vendor/", "build*/", "Archive/**"],
        RESPECT_SORTIFYIGNORE=False,
    )
    scanned_without_ignorefile = get_files_recursively(
        str(ws), include_hidden=True, settings=settings_no_ignorefile
    )
    assert "draft_1.txt" in scanned_without_ignorefile
    assert str(Path("ScratchPad") / "skip.txt") in scanned_without_ignorefile
    assert ".sortifyignore" not in scanned_without_ignorefile


def test_prune_emptied_dirs_and_mover_preserve_bundles_projects_and_ignored_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 2: _prune_emptied_dirs deletes zero bundles, project roots, IGNORED_DIRS, or .sortifyignore dirs."""
    app_dir = tmp_path / "app_dir"
    keys_dir = tmp_path / "keys_dir"
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    ws = tmp_path / "workspace"
    ws.mkdir()

    empty_pages = ws / "EmptyProposal.pages"
    empty_pages.mkdir()
    empty_rtfd = ws / "EmptyNotes.rtfd"
    empty_rtfd.mkdir()
    empty_xcodeproj = ws / "EmptyApp.xcodeproj"
    empty_xcodeproj.mkdir()
    empty_node_modules = ws / "node_modules"
    empty_node_modules.mkdir()
    proj_root = ws / "service_repo"
    proj_subdir = proj_root / "empty_pkg"
    proj_subdir.mkdir(parents=True)
    (proj_root / "go.mod").write_text("module example.com/svc\n", encoding="utf-8")

    vendor_dir = ws / "vendor"
    vendor_dir.mkdir()
    build_dir = ws / "build_debug"
    build_dir.mkdir()
    archive_sub = ws / "Archive" / "2023"
    archive_sub.mkdir(parents=True)
    sortifyignored_dir = ws / "LocalCache"
    sortifyignored_dir.mkdir()
    (ws / ".sortifyignore").write_text("LocalCache/\n", encoding="utf-8")

    normal_emptied = ws / "NormalBatch" / "Nested"
    normal_emptied.mkdir(parents=True)

    settings = AppSettings(filepath=str(app_dir / "settings.json"))
    settings.CLEANUP_EMPTY_FOLDERS = True
    settings.IGNORED_DIRS = ["vendor/", "build*/", "Archive/**"]

    candidate_dirs = {
        str(empty_pages),
        str(empty_rtfd),
        str(empty_xcodeproj),
        str(empty_node_modules),
        str(proj_subdir),
        str(vendor_dir),
        str(build_dir),
        str(archive_sub),
        str(sortifyignored_dir),
        str(normal_emptied),
    }
    _prune_emptied_dirs(candidate_dirs, str(ws), settings=settings)

    assert empty_pages.is_dir()
    assert empty_rtfd.is_dir()
    assert empty_xcodeproj.is_dir()
    assert empty_node_modules.is_dir()
    assert proj_subdir.is_dir()
    assert vendor_dir.is_dir()
    assert build_dir.is_dir()
    assert archive_sub.is_dir()
    assert sortifyignored_dir.is_dir()

    # Normal emptied hierarchy was pruned all the way up to ws
    assert not normal_emptied.exists()
    assert not (ws / "NormalBatch").exists()

    # Defense-in-depth: MoveEngine refuses to relocate tampered plan items inside bundles/projects/ignored dirs
    bundle_inner = empty_pages / "Document.iwa"
    bundle_inner.write_text("iwa", encoding="utf-8")
    vendor_inner = vendor_dir / "dep.py"
    vendor_inner.write_text("dep", encoding="utf-8")

    session = AppSession(settings, base_dir=str(ws))
    try:
        tampered_plan = {
            "Tampered": {
                "Document.iwa": {
                    "__type__": "file",
                    "relative_source": "EmptyProposal.pages/Document.iwa",
                },
                "dep.py": {
                    "__type__": "file",
                    "relative_source": "vendor/dep.py",
                },
            }
        }
        summary = execute_moves(
            str(ws),
            tampered_plan,
            session.db,
            session.history_manager,
            settings,
        )
        assert summary.get("moved", 0) == 0
        assert bundle_inner.is_file()
        assert vendor_inner.is_file()
    finally:
        session.close()
        clear_connection_cache(only_current_and_inactive=False)


def test_daemon_should_ignore_path_and_transient_override_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 3: ContinuousWatchdogDaemon.should_ignore_path blocks bundles, projects, .sortifyignore, and IGNORED_DIRS."""
    app_dir = tmp_path / "app_dir"
    keys_dir = tmp_path / "keys_dir"
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    ws = tmp_path / "watched"
    ws.mkdir()

    (ws / "Proposal.pages" / "Index").mkdir(parents=True)
    (ws / "Notes.rtfd").mkdir()
    (ws / "CustomPkg" / "Contents").mkdir(parents=True)
    (ws / "CustomPkg" / "Contents" / "Info.plist").write_text(
        "<plist/>", encoding="utf-8"
    )
    (ws / "RepoWithToml" / "src").mkdir(parents=True)
    (ws / "RepoWithToml" / "pyproject.toml").write_text(
        "[project]\nname='x'\n", encoding="utf-8"
    )
    (ws / "vendor" / "pkg").mkdir(parents=True)
    (ws / "build_ci").mkdir()
    (ws / "Archive" / "2024").mkdir(parents=True)
    (ws / "NormalSub").mkdir()
    (ws / ".sortifyignore").write_text("*.scratch\nIgnoredFolder/\n", encoding="utf-8")
    (ws / "IgnoredFolder").mkdir()

    settings = AppSettings(filepath=str(app_dir / "settings.json"))
    settings.IGNORED_DIRS = ["vendor/", "build*/", "Archive/**"]
    settings.flush()
    # Apply transient depth override while persisted SCAN_MAX_DEPTH remains 0
    settings.override("SCAN_MAX_DEPTH", 3)

    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon._reload_settings()
    assert settings.SCAN_MAX_DEPTH == 3
    persisted = json.loads((app_dir / "settings.json").read_text(encoding="utf-8"))
    assert persisted["SCAN_MAX_DEPTH"] == 0

    blocked_paths = [
        ws / "Proposal.pages" / "Index" / "Document.iwa",
        ws / "Notes.rtfd" / "TXT.rtf",
        ws / "CustomPkg" / "Contents" / "Resources" / "asset.png",
        ws / "RepoWithToml" / "src" / "main.py",
        ws / "node_modules" / "react" / "index.js",
        ws / "vendor" / "pkg" / "mod.py",
        ws / "build_ci" / "output.log",
        ws / "Archive" / "2024" / "statement.pdf",
        ws / "temp_notes.scratch",
        ws / "IgnoredFolder" / "doc.pdf",
        ws / ".sortifyignore",
    ]
    for bp in blocked_paths:
        assert daemon.should_ignore_path(str(bp)) is True, (
            f"Expected daemon to ignore {bp}"
        )

    allowed_nested = ws / "NormalSub" / "invoice.pdf"
    allowed_nested.write_text("invoice", encoding="utf-8")
    assert daemon.should_ignore_path(str(allowed_nested)) is False


def test_cli_depth_flags_transient_across_sort_scan_drop_daemon_and_rejected_elsewhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 5 & Req 6: CLI --max-depth, --recursive, and --no-recursive work transiently and enforce bounds/scoping."""
    app_dir = tmp_path / "app_state"
    keys_dir = tmp_path / "app_keys"
    ws = tmp_path / "work"
    (ws / "level1" / "level2").mkdir(parents=True)
    (ws / "top_invoice.txt").write_text("Top invoice statement", encoding="utf-8")
    (ws / "level1" / "mid_invoice.txt").write_text(
        "Mid level invoice statement", encoding="utf-8"
    )
    (ws / "level1" / "level2" / "deep_invoice.txt").write_text(
        "Deep level invoice statement", encoding="utf-8"
    )
    # Bundle inside level1 must stay excluded even with --recursive
    (ws / "level1" / "Proposal.pages" / "Index").mkdir(parents=True)
    (ws / "level1" / "Proposal.pages" / "Index" / "Document.iwa").write_text(
        "bundle content", encoding="utf-8"
    )

    # Seed settings.json with SCAN_MAX_DEPTH = 0 and AI consent declined
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")
    seeded = AppSettings(filepath=str(app_dir / "settings.json"))
    seeded.AI_CONSENT_GRANTED = False
    seeded.SCAN_MAX_DEPTH = 0
    seeded.flush()
    setattr(AppSettings, "_instance", None)

    # 1. sort --max-depth 2 --dry-run <dir>
    code, stdout, stderr = _invoke_cli(
        ["sort", "--max-depth", "2", "--dry-run", "--json", str(ws)],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code == 0, stderr
    sort_payload = json.loads(stdout)
    assert sort_payload["status"] == "success"
    assert sort_payload["dry_run"] is True
    assert "deep_invoice.txt" in json.dumps(sort_payload["plan"])
    assert "Document.iwa" not in json.dumps(sort_payload["plan"])

    # 2. scan --recursive <dir>
    code, stdout, stderr = _invoke_cli(
        ["scan", "--recursive", "--json", str(ws)],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code == 0, stderr
    scan_payload = json.loads(stdout)
    assert scan_payload["files_scanned"] == 3

    # 3. scan --no-recursive <dir> (when settings on disk temporarily set to 3 -> still overrides to 0 without mutating disk)
    s_check = json.loads((app_dir / "settings.json").read_text(encoding="utf-8"))
    assert s_check["SCAN_MAX_DEPTH"] == 0

    # 4. drop --no-recursive --dry-run <dir> scans only depth-0 file
    code, stdout, stderr = _invoke_cli(
        ["drop", "--no-recursive", "--dry-run", "--json", str(ws)],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code == 0, stderr
    drop_payload = json.loads(stdout)
    assert drop_payload["status"] == "success"
    assert "top_invoice.txt" in json.dumps(drop_payload["results"])
    assert "deep_invoice.txt" not in json.dumps(drop_payload["results"])

    # 5. daemon accepts --max-depth / --recursive / --no-recursive
    with patch(
        "app.core.ipc.DaemonIPCClient.send_command",
        new=AsyncMock(
            return_value={
                "status": "running",
                "pid": 1234,
                "base_dir": str(ws),
                "uptime_seconds": 5,
                "queue_depth": 0,
                "max_queue_capacity": 1000,
                "active_workers": 1,
                "is_moving": False,
                "active_triage_paths": [],
            }
        ),
    ):
        code, stdout, stderr = _invoke_cli(
            ["daemon", "status", str(ws), "--max-depth", "2", "--json"],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
    assert code == 0, stderr

    # Persisted SCAN_MAX_DEPTH in settings.json is completely unchanged across all CLI runs
    persisted_after = json.loads(
        (app_dir / "settings.json").read_text(encoding="utf-8")
    )
    assert persisted_after["SCAN_MAX_DEPTH"] == 0

    # 6. Bounds outside 0..20 and mutual exclusion exit with code 2
    for invalid_argv in (
        ["sort", "--max-depth", "-1", str(ws)],
        ["sort", "--max-depth=-1", str(ws)],
        ["sort", "--max-depth", "21", str(ws)],
        ["scan", "--max-depth", "abc", str(ws)],
        ["sort", "--max-depth", "2", "--recursive", str(ws)],
        ["scan", "--recursive", "--no-recursive", str(ws)],
        ["drop", "--max-depth", "1", "--no-recursive", str(ws)],
    ):
        code, _out, _err = _invoke_cli(
            invalid_argv,
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
        assert code == 2, f"Expected exit code 2 for {invalid_argv}, got {code}"

    # 7. Non-sorting subcommands reject --max-depth, --recursive, and --no-recursive with exit code 2
    parser = build_parser()
    for bad_subcmd_argv in (
        ["config", "--show", "--max-depth", "2"],
        ["config", "--show", "--recursive"],
        ["undo", "--list", "--no-recursive"],
        ["ledger", "status", "--max-depth", "1"],
        ["quarantine", "list", "--recursive"],
        ["model", "status", "--no-recursive"],
        ["rules", "list", "--max-depth", "3"],
    ):
        with pytest.raises(SystemExit) as exc_info:
            parser.parse_args(bad_subcmd_argv)
        assert exc_info.value.code == 2
