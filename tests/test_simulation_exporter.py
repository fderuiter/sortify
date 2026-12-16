"""Unit test suite for SimulationExporter engine."""

import json
import os
import time
from pathlib import Path

import pytest

from smart_autosorter.core.simulation_exporter import SimulationExporter


def _is_ci_or_parallel() -> bool:
    return (
        "PYTEST_XDIST_WORKER" in os.environ
        or "CI" in os.environ
        or os.environ.get("GITHUB_ACTIONS") == "true"
        or os.name == "nt"
    )


@pytest.fixture
def sample_plan_with_data(tmp_path):
    f1 = tmp_path / "financial_doc.pdf"
    f1.write_text("Financial audit document content.")
    f2 = tmp_path / "secret_key.txt"
    f2.write_text("Secret API key sk_live_12345678901234567890123456.")

    plan = {
        "Finance": {
            "financial_doc.pdf": {
                "__type__": "file",
                "filepath": str(f1),
                "relative_source": "financial_doc.pdf",
                "target_filename": "financial_doc.pdf",
                "sensitivity_rating": "HIGH",
                "sensitivity_score": 0.85,
                "confirmed": True,
            },
            "secret_key.txt": {
                "__type__": "file",
                "filepath": str(f2),
                "relative_source": "secret_key.txt",
                "target_filename": "secret_key.txt",
                "sensitivity_rating": "CRITICAL",
                "sensitivity_score": 0.95,
                "confirmed": False,
            },
        }
    }
    return plan, str(tmp_path)


def test_export_json_structure(sample_plan_with_data, tmp_path):
    plan, base_dir = sample_plan_with_data
    out_json = tmp_path / "report.json"

    exporter = SimulationExporter(plan, base_dir=base_dir)
    json_str = exporter.export_json(out_json)

    assert out_json.exists()
    parsed = json.loads(json_str)

    assert parsed["title"] == "Sortify Dry-Run Simulation Report"
    assert "generated_at" in parsed
    assert "summary" in parsed
    assert parsed["summary"]["total_files"] == 2
    assert "move_mappings" in parsed
    assert len(parsed["move_mappings"]) == 2
    assert "plan_hierarchy" in parsed


def test_export_html_structure(sample_plan_with_data, tmp_path):
    plan, base_dir = sample_plan_with_data
    out_html = tmp_path / "report.html"

    exporter = SimulationExporter(plan, base_dir=base_dir)
    html_str = exporter.export_html(out_html)

    assert out_html.exists()
    assert "<!DOCTYPE html>" in html_str
    assert "Sortify Dry-Run Simulation Report" in html_str
    assert "metrics-grid" in html_str
    assert "mappingsTable" in html_str
    assert "searchInput" in html_str
    assert "filterSelect" in html_str
    # Zero external CDN resources guardrail
    assert "http://" not in html_str
    assert "https://" not in html_str


def test_export_html_escaping(tmp_path):
    """Verify dynamic strings (paths, filenames, base_directory, warnings) are escaped against XSS."""
    base_dir = str(tmp_path / "test <dir> & 'quotes'")
    plan = {
        "Sub <1>": {
            "<script>alert(1)</script>.txt": {
                "__type__": "file",
                "relative_source": "Folder & File <1>.txt",
                "target_filename": 'report "draft" <final> & note.pdf',
                "sensitivity_rating": "LOW",
                "confirmed": True,
            }
        }
    }
    simulation_results = {
        "success": True,
        "warnings": [
            "Warning with <script>alert(2)</script> & 'single' and \"double\" quotes"
        ],
    }
    exporter = SimulationExporter(
        plan, base_dir=base_dir, simulation_results=simulation_results
    )
    out_html = tmp_path / "escaped_report.html"
    html_str = exporter.export_html(out_html)

    assert out_html.exists()
    # Malicious or special characters should not appear unescaped
    assert "<script>alert(1)</script>" not in html_str
    assert "<script>alert(2)</script>" not in html_str
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in html_str
    assert "Folder &amp; File &lt;1&gt;.txt" in html_str
    assert "report &quot;draft&quot; &lt;final&gt; &amp; note.pdf" in html_str
    assert "test &lt;dir&gt; &amp; &#x27;quotes&#x27;" in html_str
    assert (
        "Warning with &lt;script&gt;alert(2)&lt;/script&gt; &amp; &#x27;single&#x27; and &quot;double&quot; quotes"
        in html_str
    )

    # Structural badge elements remain intact
    assert '<span class="badge badge-success">OK</span>' in html_str
    assert '<span class="badge badge-info">Confirmed</span>' in html_str


def test_scrubbing_user_home_and_credentials(tmp_path):
    home_dir = str(Path.home())
    home_file = os.path.join(
        home_dir, "sensitive_folder", "sk_live_999999999999999999999999.txt"
    )

    plan = {
        "Docs": {
            "sk_live_999999999999999999999999.txt": {
                "__type__": "file",
                "filepath": home_file,
                "relative_source": "sk_live_999999999999999999999999.txt",
                "target_filename": "sk_live_999999999999999999999999.txt",
                "sensitivity_rating": "HIGH",
            }
        }
    }

    exporter = SimulationExporter(plan, base_dir=home_dir)
    json_str = exporter.export_json()
    html_str = exporter.export_html()

    # User home path should be scrubbed
    assert home_dir not in json_str
    assert home_dir not in html_str
    # Sensitive credential sk_live_ should be scrubbed
    assert "sk_live_999999999999999999999999" not in json_str
    assert "sk_live_999999999999999999999999" not in html_str


def test_read_only_guardrail(sample_plan_with_data, tmp_path):
    plan, base_dir = sample_plan_with_data

    # Count files in base_dir before export
    initial_files = set(os.listdir(base_dir))

    exporter = SimulationExporter(plan, base_dir=base_dir)
    exporter.export_json()
    exporter.export_html()

    # Verify target directory remains untouched
    final_files = set(os.listdir(base_dir))
    assert initial_files == final_files


@pytest.mark.slow
def test_export_performance_large_plan(tmp_path):
    large_plan = {}
    folder = large_plan.setdefault("Archive", {})
    for i in range(10000):
        folder[f"file_{i}.txt"] = {
            "__type__": "file",
            "relative_source": f"file_{i}.txt",
            "target_filename": f"file_{i}.txt",
            "sensitivity_rating": "LOW",
        }

    exporter = SimulationExporter(large_plan, base_dir=str(tmp_path))

    start_time = time.perf_counter()
    json_content = exporter.export_json()
    html_content = exporter.export_html()
    duration = time.perf_counter() - start_time

    assert len(json_content) > 0
    assert len(html_content) > 0
    sla_threshold = 25.0 if _is_ci_or_parallel() else 5.0
    assert duration < sla_threshold


def test_cli_sort_export_report_dry_run(tmp_path, capsys):
    doc = tmp_path / "test.txt"
    doc.write_text("Sample file content for sorting.")

    out_html = tmp_path / "cli_report.html"

    from smart_autosorter.config import AppSettings
    from smart_autosorter.main import build_parser, handle_sort_command

    parser = build_parser()
    args = parser.parse_args(
        [
            "sort",
            str(tmp_path),
            "--dry-run",
            "--export-report",
            str(out_html),
        ]
    )

    settings = AppSettings()
    with pytest.raises(SystemExit) as exc_info:
        handle_sort_command(args, settings)

    assert exc_info.value.code == 0
    assert out_html.exists()
    assert "<!DOCTYPE html>" in out_html.read_text(encoding="utf-8")
    assert doc.exists()  # Dry run preserved original physical file


def test_cli_scan_export_report_json(tmp_path, capsys):
    doc = tmp_path / "doc.pdf"
    doc.write_text("PDF content sample.")

    out_json = tmp_path / "scan_report.json"

    from smart_autosorter.config import AppSettings
    from smart_autosorter.main import build_parser, handle_scan_command

    parser = build_parser()
    args = parser.parse_args(
        [
            "scan",
            str(tmp_path),
            "--export-report",
            str(out_json),
            "--report-format",
            "json",
        ]
    )

    settings = AppSettings()
    with pytest.raises(SystemExit) as exc_info:
        handle_scan_command(args, settings)

    assert exc_info.value.code == 0
    assert out_json.exists()
    parsed = json.loads(out_json.read_text(encoding="utf-8"))
    assert parsed["summary"]["total_files"] >= 1


def test_tui_export_report_modal(tmp_path):
    import asyncio

    from smart_autosorter.config import AppSettings
    from smart_autosorter.ui.tui import AutoSorterTUI

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
        app.plan = {
            "Docs": {
                "test.txt": {
                    "__type__": "file",
                    "relative_source": "test.txt",
                    "target_filename": "test.txt",
                    "sensitivity_rating": "LOW",
                }
            }
        }

        async with app.run_test() as pilot:
            # Trigger export report modal via action
            app.action_export_simulation_report()
            await pilot.pause()

            # Submit export in modal
            await pilot.press("enter")
            await pilot.pause()

            default_out = tmp_path / "simulation_report.html"
            assert default_out.exists()
            assert "<!DOCTYPE html>" in default_out.read_text(encoding="utf-8")

    asyncio.run(_test())


def test_simulation_exporter_conflict_policies_and_safety_status(tmp_path):
    """Recoverable collisions report SAFETY_HOLD on skip and WARNINGS_DETECTED on rename/overwrite, while critical collisions stay SAFETY_HOLD."""
    src_file = tmp_path / "report.pdf"
    src_file.write_text("Incoming report")
    finance_dir = tmp_path / "Finance"
    finance_dir.mkdir()
    existing_file = finance_dir / "report.pdf"
    existing_file.write_text("Existing stationary report")

    plan = {
        "Finance": {
            "report.pdf": {
                "__type__": "file",
                "source_path": str(src_file),
                "relative_source": "../report.pdf",
                "target_filename": "report.pdf",
                "confirmed": True,
            }
        }
    }

    rep_skip = SimulationExporter(
        plan, base_dir=str(tmp_path), conflict_policy="skip"
    ).generate_report_data()
    assert rep_skip["summary"]["conflict_policy"] == "skip"
    assert rep_skip["summary"]["safety_status"] == "SAFETY_HOLD"
    assert rep_skip["summary"]["collisions_count"] == 1

    rep_rename = SimulationExporter(
        plan, base_dir=str(tmp_path), conflict_policy="rename"
    ).generate_report_data()
    assert rep_rename["summary"]["conflict_policy"] == "rename"
    assert rep_rename["summary"]["safety_status"] == "WARNINGS_DETECTED"
    assert rep_rename["summary"]["collisions_count"] == 1

    rep_overwrite = SimulationExporter(
        plan, base_dir=str(tmp_path), conflict_policy="overwrite"
    ).generate_report_data()
    assert rep_overwrite["summary"]["conflict_policy"] == "overwrite"
    assert rep_overwrite["summary"]["safety_status"] == "WARNINGS_DETECTED"

    # Critical collision (destination is an existing directory) remains SAFETY_HOLD even under rename
    existing_file.unlink()
    existing_file.mkdir()
    rep_critical = SimulationExporter(
        plan, base_dir=str(tmp_path), conflict_policy="rename"
    ).generate_report_data()
    assert rep_critical["summary"]["safety_status"] == "SAFETY_HOLD"


def test_simulation_exporter_nested_routes_routing_fields_and_disposal_statuses(
    tmp_path,
):
    """_extract_move_mappings resolves nested routes inside base_dir, scrubs routing fields, and emits accurate disposal statuses."""
    nda_file = tmp_path / "nda_partner.txt"
    nda_file.write_text("Confidential NDA")
    trash_pol_file = tmp_path / "temp_build.log"
    trash_pol_file.write_text("Build log")
    dup_trash_file = tmp_path / "copy_1.pdf"
    dup_trash_file.write_text("Dup")
    dup_stage_file = tmp_path / "copy_2.pdf"
    dup_stage_file.write_text("Dup")
    dup_skip_file = tmp_path / "copy_3.pdf"
    dup_skip_file.write_text("Dup")

    secret_token = "sk_live_987654321098765432109876"
    plan = {
        "Legal": {
            "Contracts": {
                "nda_partner.txt": {
                    "__type__": "file",
                    "relative_source": "../../nda_partner.txt",
                    "target_filename": "nda_partner.txt",
                    "routed_by": "pattern",
                    "match": f"nda_{secret_token}",
                    "confirmed": True,
                }
            }
        },
        "_Trash": {
            "temp_build.log": {
                "__type__": "file",
                "source_path": "temp_build.log",
                "relative_source": "../temp_build.log",
                "target_filename": "temp_build.log",
                "routed_by": "keyword",
                "keyword": "*.log",
                "policy_action": "trash",
                "is_duplicate": False,
                "confirmed": True,
            },
            "copy_1.pdf": {
                "__type__": "file",
                "source_path": str(dup_trash_file),
                "relative_source": "../copy_1.pdf",
                "target_filename": "copy_1.pdf",
                "policy_action": "trash",
                "duplicate_action": "trash",
                "is_duplicate": True,
                "confirmed": True,
            },
        },
        "Docs": {
            "copy_2.pdf": {
                "__type__": "file",
                "source_path": str(dup_stage_file),
                "relative_source": "../copy_2.pdf",
                "target_filename": "copy_2.pdf",
                "duplicate_action": "stage",
                "is_duplicate": True,
                "confirmed": True,
            },
            "copy_3.pdf": {
                "__type__": "file",
                "source_path": str(dup_skip_file),
                "relative_source": "../copy_3.pdf",
                "target_filename": "copy_3.pdf",
                "duplicate_action": "skip",
                "is_duplicate": True,
                "is_excluded": True,
                "is_checked": False,
                "confirmed": True,
            },
        },
    }

    exporter = SimulationExporter(
        plan, base_dir=str(tmp_path), conflict_policy="rename"
    )
    data = exporter.generate_report_data()
    by_fn = {m["target_filename"]: m for m in data["move_mappings"]}

    nda_entry = by_fn["nda_partner.txt"]
    assert nda_entry["source_path"] == exporter._scrub(str(nda_file))
    assert nda_entry["routed_by"] == "pattern"
    assert secret_token not in (nda_entry["match"] or "")
    assert nda_entry["status"] == "PLANNED"

    pol_trash_entry = by_fn["temp_build.log"]
    assert pol_trash_entry["source_path"] == exporter._scrub(str(trash_pol_file))
    assert pol_trash_entry["routed_by"] == "keyword"
    assert pol_trash_entry["match"] == "*.log"
    assert pol_trash_entry["policy_action"] == "trash"
    assert pol_trash_entry["status"] == "POLICY_TRASH"

    assert by_fn["copy_1.pdf"]["status"] == "DUPLICATE_TRASH"
    assert by_fn["copy_2.pdf"]["status"] == "DUPLICATE_STAGED"
    assert by_fn["copy_3.pdf"]["status"] == "DUPLICATE_SKIPPED"


def test_tui_export_report_modal_uses_settings_conflict_policy(tmp_path):
    """TUI action_export_simulation_report passes settings.CONFLICT_POLICY to SimulationExporter."""
    import asyncio

    from smart_autosorter.config import AppSettings
    from smart_autosorter.ui.tui import AutoSorterTUI

    src_doc = tmp_path / "test.txt"
    src_doc.write_text("Incoming text")
    docs_dir = tmp_path / "Docs"
    docs_dir.mkdir()
    (docs_dir / "test.txt").write_text("Stationary text")

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        settings.override("CONFLICT_POLICY", "rename")
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
        app.plan = {
            "Docs": {
                "test.txt": {
                    "__type__": "file",
                    "source_path": str(src_doc),
                    "relative_source": "../test.txt",
                    "target_filename": "test.txt",
                    "sensitivity_rating": "LOW",
                    "confirmed": True,
                }
            }
        }

        out_json = tmp_path / "tui_policy_report.json"
        async with app.run_test() as pilot:
            app.action_export_simulation_report()
            await pilot.pause()
            app.screen.dismiss((str(out_json), "json"))
            await pilot.pause()

            assert out_json.exists()
            parsed = json.loads(out_json.read_text(encoding="utf-8"))
            assert parsed["summary"]["conflict_policy"] == "rename"
            assert parsed["summary"]["safety_status"] == "WARNINGS_DETECTED"

    asyncio.run(_test())
