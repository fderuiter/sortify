"""Regression tests for sharing file hashes and EasyOCR readiness across planning stages."""

from __future__ import annotations

import os
import struct
import zipfile
from pathlib import Path
from unittest import mock

from smart_autosorter.config import AppSettings
from smart_autosorter.core import extractor as extractor_mod
from smart_autosorter.core import metadata as metadata_mod
from smart_autosorter.core import model_registry as model_registry_mod
from smart_autosorter.core import resilient_file_ops as rfo_mod
from smart_autosorter.core.pipeline import SortPipeline
from smart_autosorter.core.session import AppSession


def _write_docx_with_metadata(path: Path, body_xml: str, author: str) -> None:
    """Create a minimal .docx archive where only docProps/core.xml differs."""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="urn:schemas-microsoft-com:office:content-types"></Types>',
        )
        zf.writestr("word/document.xml", body_xml)
        zf.writestr(
            "docProps/core.xml",
            f"<cp:coreProperties><dc:creator>{author}</dc:creator></cp:coreProperties>",
        )


def _write_xlsx_with_metadata(path: Path, sheet_xml: str, author: str) -> None:
    """Create a minimal .xlsx archive where only docProps/core.xml differs."""
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="urn:schemas-microsoft-com:office:content-types"></Types>',
        )
        zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
        zf.writestr(
            "docProps/core.xml",
            f"<cp:coreProperties><dc:creator>{author}</dc:creator></cp:coreProperties>",
        )


def _write_mp3_with_id3(path: Path, title_tag: bytes, audio_frames: bytes) -> None:
    """Create a synthetic MP3 with an ID3v2 header so get_file_hash strips the tag."""
    payload = title_tag.ljust(32, b"\x00")
    size = len(payload)
    synchsafe = bytes(
        [
            (size >> 21) & 0x7F,
            (size >> 14) & 0x7F,
            (size >> 7) & 0x7F,
            size & 0x7F,
        ]
    )
    header = b"ID3\x03\x00\x00" + synchsafe + payload
    path.write_bytes(header + audio_frames)


def _write_m4a_with_tag(path: Path, tag_bytes: bytes, audio_payload: bytes) -> None:
    """Create a synthetic M4A with an ftyp/free tag box before mdat."""
    tag_body = tag_bytes.ljust(16, b"\x00")
    ftyp_box = struct.pack(">I4s", 8 + len(tag_body), b"ftyp") + tag_body
    mdat_box = struct.pack(">I4s", 8 + len(audio_payload), b"mdat") + audio_payload
    path.write_bytes(ftyp_box + mdat_box)


def _make_settings(**overrides) -> AppSettings:
    """Instantiate AppSettings and apply attribute overrides."""
    settings = AppSettings()
    for key, value in overrides.items():
        setattr(settings, key, value)
    return settings


def _collect_plan_nodes(plan_dict: dict) -> list[tuple[str, str, dict]]:
    """Flatten SortingPlan.plan into (folder, key, node_dict) tuples."""
    results: list[tuple[str, str, dict]] = []

    def _walk(node: dict, folder: str) -> None:
        for k, v in node.items():
            if isinstance(v, dict):
                if (
                    "source_path" in v
                    or "relative_source" in v
                    or "duplicate_action" in v
                ):
                    results.append((folder, k, v))
                else:
                    sub = f"{folder}/{k}" if folder else k
                    _walk(v, sub)

    _walk(plan_dict, "")
    return results


def _create_mixed_workspace(ws: Path) -> list[str]:
    """Create mixed .txt, .pdf, and .png files including same-size and byte-identical pairs."""
    ws.mkdir(parents=True, exist_ok=True)
    # 4 .txt files: 2 byte-identical, 2 same-size distinct
    (ws / "alpha.txt").write_text(
        "quarterly financial report 2026 AAAA", encoding="utf-8"
    )
    (ws / "alpha_copy.txt").write_text(
        "quarterly financial report 2026 AAAA", encoding="utf-8"
    )
    (ws / "beta.txt").write_text(
        "quarterly financial report 2026 BBBB", encoding="utf-8"
    )
    (ws / "gamma.txt").write_text("engineering architecture notes", encoding="utf-8")

    # 2 .pdf files (same size, distinct content)
    (ws / "doc1.pdf").write_bytes(b"%PDF-1.4\n1 0 obj\n(hello 1)\nendobj\n%%EOF\n")
    (ws / "doc2.pdf").write_bytes(b"%PDF-1.4\n1 0 obj\n(hello 2)\nendobj\n%%EOF\n")

    # 2 .png files (same size, identical content)
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40
    (ws / "img1.png").write_bytes(png_bytes)
    (ws / "img2.png").write_bytes(png_bytes)

    return sorted(p.name for p in ws.iterdir() if p.is_file())


def test_plan_duplicate_action_off_hashes_once_and_probes_ocr_once(tmp_path: Path):
    """With DUPLICATE_ACTION='off', each file hashes once, raw_file_hash is never called, and EasyOCR probes once."""
    ws = tmp_path / "ws_off"
    files = _create_mixed_workspace(ws)
    settings = _make_settings(DUPLICATE_ACTION="off", MAX_WORKERS=2)
    session = AppSession(settings=settings, base_dir=str(ws))

    meta_hash_calls: list[str] = []
    ext_hash_calls: list[str] = []
    raw_hash_calls: list[str] = []
    ocr_probe_calls: int = 0
    group_calls: int = 0

    orig_meta_hash = metadata_mod.get_file_hash
    orig_ext_hash = extractor_mod.get_file_hash
    orig_raw_hash = rfo_mod.raw_file_hash
    orig_group = rfo_mod.group_byte_identical_files
    orig_ocr = model_registry_mod.inspect_easyocr_runtime_state

    def spy_meta_hash(fp: str) -> str:
        meta_hash_calls.append(fp)
        return orig_meta_hash(fp)

    def spy_ext_hash(fp: str) -> str:
        ext_hash_calls.append(fp)
        return orig_ext_hash(fp)

    def spy_raw_hash(fp, *args, **kwargs) -> str:
        raw_hash_calls.append(str(fp))
        return orig_raw_hash(fp, *args, **kwargs)

    def spy_group(*args, **kwargs):
        nonlocal group_calls
        group_calls += 1
        return orig_group(*args, **kwargs)

    def spy_ocr(*args, **kwargs):
        nonlocal ocr_probe_calls
        ocr_probe_calls += 1
        return orig_ocr(*args, **kwargs)

    try:
        with (
            mock.patch.object(metadata_mod, "get_file_hash", side_effect=spy_meta_hash),
            mock.patch.object(extractor_mod, "get_file_hash", side_effect=spy_ext_hash),
            mock.patch.object(rfo_mod, "raw_file_hash", side_effect=spy_raw_hash),
            mock.patch.object(
                rfo_mod, "group_byte_identical_files", side_effect=spy_group
            ),
            mock.patch.object(
                model_registry_mod, "inspect_easyocr_runtime_state", side_effect=spy_ocr
            ),
            mock.patch.object(
                extractor_mod,
                "extract_file_text",
                side_effect=lambda p, **_kw: f"text for {os.path.basename(p)}",
            ),
        ):
            pipeline = SortPipeline(session=session)
            plan = pipeline.plan(items=files)
            assert plan is not None

        assert len(meta_hash_calls) == 0, (
            "MetadataPass should defer hashing when hash_to_target is empty"
        )
        assert len(ext_hash_calls) == len(files)
        assert len(raw_hash_calls) == 0
        assert group_calls == 0
        assert ocr_probe_calls == 1
    finally:
        session.close()


def test_plan_duplicate_action_skip_reuses_raw_hashes_and_probes_ocr_once(
    tmp_path: Path,
):
    """With DUPLICATE_ACTION='skip', standard files hash once total, raw_file_hash is skipped, and duplicates are still verified."""
    ws = tmp_path / "ws_skip"
    files = _create_mixed_workspace(ws)
    settings = _make_settings(DUPLICATE_ACTION="skip", MAX_WORKERS=2)
    session = AppSession(settings=settings, base_dir=str(ws))

    ext_hash_calls: list[str] = []
    raw_hash_calls: list[str] = []
    same_content_calls: list[tuple[str, str]] = []
    ocr_probe_calls: int = 0

    orig_ext_hash = extractor_mod.get_file_hash
    orig_raw_hash = rfo_mod.raw_file_hash
    orig_same = rfo_mod.same_file_content
    orig_ocr = model_registry_mod.inspect_easyocr_runtime_state

    def spy_ext_hash(fp: str) -> str:
        ext_hash_calls.append(fp)
        return orig_ext_hash(fp)

    def spy_raw_hash(fp, *args, **kwargs) -> str:
        raw_hash_calls.append(str(fp))
        return orig_raw_hash(fp, *args, **kwargs)

    def spy_same(a: str, b: str) -> bool:
        same_content_calls.append((a, b))
        return orig_same(a, b)

    def spy_ocr(*args, **kwargs):
        nonlocal ocr_probe_calls
        ocr_probe_calls += 1
        return orig_ocr(*args, **kwargs)

    try:
        with (
            mock.patch.object(extractor_mod, "get_file_hash", side_effect=spy_ext_hash),
            mock.patch.object(rfo_mod, "raw_file_hash", side_effect=spy_raw_hash),
            mock.patch.object(rfo_mod, "same_file_content", side_effect=spy_same),
            mock.patch.object(
                model_registry_mod, "inspect_easyocr_runtime_state", side_effect=spy_ocr
            ),
            mock.patch.object(
                extractor_mod,
                "extract_file_text",
                side_effect=lambda p, **_kw: f"text for {os.path.basename(p)}",
            ),
        ):
            pipeline = SortPipeline(session=session)
            plan = pipeline.plan(items=files)
            assert plan is not None

        assert len(ext_hash_calls) == len(files)
        assert len(raw_hash_calls) == 0, (
            "Standard files should reuse precomputed raw digests"
        )
        assert ocr_probe_calls == 1
        # Byte-for-byte verification must still run for the two identical pairs (alpha/alpha_copy and img1/img2)
        assert len(same_content_calls) == 2

        nodes = _collect_plan_nodes(plan.plan)
        skipped_names = {
            os.path.basename(n.get("source_path") or k)
            for _, k, n in nodes
            if n.get("duplicate_action") == "skip"
        }
        assert "alpha_copy.txt" in skipped_names
        assert "img2.png" in skipped_names
    finally:
        session.close()


def test_plan_with_verified_history_hashes_at_most_once_per_file(tmp_path: Path):
    """When hash_to_target is non-empty, each planned file hashes at most once across MetadataPass and extraction."""
    ws = tmp_path / "ws_hist"
    ws.mkdir()
    known = ws / "known.txt"
    fresh = ws / "fresh.txt"
    known.write_text("known historical invoice content", encoding="utf-8")
    fresh.write_text("brand new unclassified document", encoding="utf-8")

    settings = _make_settings(DUPLICATE_ACTION="off", MAX_WORKERS=1)
    session = AppSession(settings=settings, base_dir=str(ws))

    try:
        known_hash = extractor_mod.get_file_hash(str(known))
        session.db.upsert_document(
            str(ws),
            "old_known.txt",
            known_hash,
            "known historical invoice content",
        )
        session.db.set_user_verified_target(str(ws), known_hash, "Finance/Invoices")

        meta_calls: list[str] = []
        ext_calls: list[str] = []
        orig_hash = extractor_mod.get_file_hash

        def spy_meta(fp: str) -> str:
            meta_calls.append(os.path.normpath(os.path.abspath(fp)))
            return orig_hash(fp)

        def spy_ext(fp: str) -> str:
            ext_calls.append(os.path.normpath(os.path.abspath(fp)))
            return orig_hash(fp)

        with (
            mock.patch.object(metadata_mod, "get_file_hash", side_effect=spy_meta),
            mock.patch.object(extractor_mod, "get_file_hash", side_effect=spy_ext),
        ):
            pipeline = SortPipeline(session=session)
            plan = pipeline.plan(items=["known.txt", "fresh.txt"])
            assert plan is not None

        # MetadataPass hashed both files to check hash_to_target; extraction reused fresh.txt's hash
        assert len(meta_calls) == 2
        assert len(ext_calls) == 0, (
            "Extraction worker should reuse digest computed in MetadataPass"
        )
    finally:
        session.close()


def test_plan_duplicate_action_off_with_active_duplicate_policy_runs_grouping(
    tmp_path: Path,
):
    """DUPLICATE_ACTION='off' with an active type=='duplicate' policy still runs duplicate grouping and routes duplicates."""
    ws = tmp_path / "ws_dup_pol"
    ws.mkdir()
    (ws / "a_orig.txt").write_text("identical body content 12345", encoding="utf-8")
    (ws / "b_dup.txt").write_text("identical body content 12345", encoding="utf-8")

    settings = _make_settings(
        DUPLICATE_ACTION="off",
        MAX_WORKERS=1,
        POLICIES=[
            {
                "type": "duplicate",
                "target_path": "Duplicates",
                "priority": 95,
                "enabled": True,
            }
        ],
    )
    session = AppSession(settings=settings, base_dir=str(ws))

    group_calls = 0
    raw_calls = 0
    orig_group = rfo_mod.group_byte_identical_files
    orig_raw = rfo_mod.raw_file_hash

    def spy_group(*args, **kwargs):
        nonlocal group_calls
        group_calls += 1
        return orig_group(*args, **kwargs)

    def spy_raw(*args, **kwargs):
        nonlocal raw_calls
        raw_calls += 1
        return orig_raw(*args, **kwargs)

    try:
        with (
            mock.patch.object(
                rfo_mod, "group_byte_identical_files", side_effect=spy_group
            ),
            mock.patch.object(rfo_mod, "raw_file_hash", side_effect=spy_raw),
        ):
            pipeline = SortPipeline(session=session)
            plan = pipeline.plan(items=["a_orig.txt", "b_dup.txt"])
            assert plan is not None

        assert group_calls == 1
        assert raw_calls == 0
        nodes = _collect_plan_nodes(plan.plan)
        dup_folders = [
            folder
            for folder, k, n in nodes
            if os.path.basename(n.get("source_path") or k) == "b_dup.txt"
        ]
        assert dup_folders == ["Duplicates"]
    finally:
        session.close()


def test_plan_media_and_office_files_never_use_tag_stripped_hashes_for_dedup(
    tmp_path: Path,
):
    """Tag-stripped extensions (.mp3, .m4a, .docx, .xlsx) are excluded from precomputed_raw_hashes and never false-match."""
    ws = tmp_path / "ws_media"
    ws.mkdir()

    # Equal byte lengths, identical payloads, differing metadata headers/tags
    _write_mp3_with_id3(ws / "song_a.mp3", b"Track A", b"\xff\xfb\x90\x00" * 64)
    _write_mp3_with_id3(ws / "song_b.mp3", b"Track B", b"\xff\xfb\x90\x00" * 64)

    _write_m4a_with_tag(ws / "clip_a.m4a", b"Artist A", b"\x11\x22\x33\x44" * 64)
    _write_m4a_with_tag(ws / "clip_b.m4a", b"Artist B", b"\x11\x22\x33\x44" * 64)

    body = "<w:document><w:body><w:p><w:r><w:t>Same body</w:t></w:r></w:p></w:body></w:document>"
    _write_docx_with_metadata(ws / "doc_a.docx", body, "Alice")
    _write_docx_with_metadata(ws / "doc_b.docx", body, "Bobby")

    sheet = "<worksheet><sheetData><row><c><v>42</v></c></row></sheetData></worksheet>"
    _write_xlsx_with_metadata(ws / "book_a.xlsx", sheet, "Alice")
    _write_xlsx_with_metadata(ws / "book_b.xlsx", sheet, "Bobby")

    # Sanity check: each pair has identical byte size and identical get_file_hash (tag-stripped)
    for a_name, b_name in [
        ("song_a.mp3", "song_b.mp3"),
        ("clip_a.m4a", "clip_b.m4a"),
        ("doc_a.docx", "doc_b.docx"),
        ("book_a.xlsx", "book_b.xlsx"),
    ]:
        p_a, p_b = ws / a_name, ws / b_name
        assert p_a.stat().st_size == p_b.stat().st_size
        assert extractor_mod.get_file_hash(str(p_a)) == extractor_mod.get_file_hash(
            str(p_b)
        )
        assert rfo_mod.raw_file_hash(str(p_a)) != rfo_mod.raw_file_hash(str(p_b))

    settings = _make_settings(DUPLICATE_ACTION="skip", MAX_WORKERS=2)
    session = AppSession(settings=settings, base_dir=str(ws))

    raw_hashed_paths: list[str] = []
    orig_raw = rfo_mod.raw_file_hash

    def spy_raw(fp, *args, **kwargs) -> str:
        raw_hashed_paths.append(os.path.basename(str(fp)))
        return orig_raw(fp, *args, **kwargs)

    items = sorted(p.name for p in ws.iterdir() if p.is_file())
    try:
        with (
            mock.patch.object(rfo_mod, "raw_file_hash", side_effect=spy_raw),
            mock.patch.object(
                extractor_mod,
                "extract_file_text",
                side_effect=lambda p, **_kw: f"content {os.path.basename(p)}",
            ),
        ):
            pipeline = SortPipeline(session=session)
            plan = pipeline.plan(items=items)
            assert plan is not None

        # All 8 media/office files must have been hashed via raw_file_hash
        assert set(raw_hashed_paths) == set(items)

        # None of them may be flagged as byte-identical duplicates
        nodes = _collect_plan_nodes(plan.plan)
        for _, _, node in nodes:
            assert not node.get("is_duplicate")
            assert not node.get("duplicate_action")
    finally:
        session.close()


def test_build_corpus_generator_skips_ocr_probe_without_pdf_or_images(tmp_path: Path):
    """build_corpus_generator does not probe EasyOCR when no PDF or image files are present."""
    (tmp_path / "a.txt").write_text("hello world", encoding="utf-8")
    (tmp_path / "b.txt").write_text("second file", encoding="utf-8")

    with mock.patch.object(
        model_registry_mod,
        "inspect_easyocr_runtime_state",
        side_effect=AssertionError("Should not probe EasyOCR for text-only items"),
    ):
        shared: dict[str, str] = {}
        chunks = list(
            extractor_mod.build_corpus_generator(
                base_dir=str(tmp_path),
                items_to_sort=["a.txt", "b.txt"],
                progress_callback=lambda *a, **k: None,
                max_workers=2,
                db=None,
                settings=AppSettings(),
                precomputed_hashes=shared,
            )
        )
        assert len(chunks) == 1
        assert len(shared) == 2


def test_plan_compatible_with_minimal_session_double(tmp_path: Path):
    """SortPipeline.plan respects inspect.signature on session.generate_sorting_plan test doubles."""
    ws = tmp_path / "ws_double"
    ws.mkdir()
    (ws / "note.txt").write_text("minimal double test", encoding="utf-8")

    received_kwargs: dict = {}

    class MinimalSession:
        def __init__(self, base_dir: str, settings: AppSettings):
            self.base_dir = base_dir
            self.source_dirs = [base_dir]
            self.settings = settings
            self.db = None

        def partial_fit(self, chunk):
            pass

        def generate_sorting_plan(self, fast_path_only: bool = False):
            received_kwargs["fast_path_only"] = fast_path_only
            return {}

    settings = _make_settings(DUPLICATE_ACTION="skip", MAX_WORKERS=1)
    session = MinimalSession(str(ws), settings)
    pipeline = SortPipeline(session=session)
    plan = pipeline.plan(items=["note.txt"])
    assert plan == {}
    assert received_kwargs == {"fast_path_only": False}
