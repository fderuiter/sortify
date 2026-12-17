import json
import os
import subprocess
import sys

import pytest

from scripts.snapshot_merge_driver import (
    run_git_setup,
    run_json_merge_driver,
    run_svg_merge_driver,
)
from scripts.snapshot_utils import (
    compute_payload_checksum,
    extract_metadata_and_payload,
)


@pytest.fixture
def base_dir():
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_gitattributes_registration(base_dir):
    """Verify .gitattributes defines custom merge drivers for API snapshots and TUI SVGs."""
    gitattributes_path = os.path.join(base_dir, ".gitattributes")
    assert os.path.exists(gitattributes_path)
    with open(gitattributes_path, encoding="utf-8") as f:
        content = f.read()

    assert "tests/snapshots/api_snapshot.json merge=snapshot-json" in content
    assert "merge=snapshot-json" in content
    assert "tests/snapshots/tui_svg/*.svg merge=snapshot-svg" in content
    for generated_path in (
        "tests/snapshots/api/**/*.json merge=snapshot-json linguist-generated=true",
        "tests/snapshots/tui_svg/*.svg merge=snapshot-svg linguist-generated=true",
        "docs/admin_guide.md linguist-generated=true",
        "docs/api_reference.md linguist-generated=true",
        "docs/keyboard_shortcuts.md linguist-generated=true",
        "docs/ui.md linguist-generated=true",
        "app/config_schema.json linguist-generated=true",
        "uv.lock linguist-generated=true",
    ):
        assert generated_path in content


def test_checksum_computation():
    """Verify payload SHA-256 checksum calculation is canonical and deterministic."""
    payload = {
        "classes": [{"class_name": "TestClass", "decorators": [], "methods": []}],
        "functions": [],
    }
    checksum1 = compute_payload_checksum(payload)
    checksum2 = compute_payload_checksum(payload)
    assert checksum1 == checksum2
    assert len(checksum1) == 64  # SHA-256 hex digest length


def test_concurrent_json_additions_and_checksum_update(tmp_path):
    """Verify concurrent non-conflicting additions in JSON snapshots merge automatically with updated checksum."""
    o_data = {
        "_metadata": {"checksum": "old"},
        "classes": [
            {
                "class_name": "BaseClass",
                "decorators": [],
                "methods": [
                    {
                        "async": False,
                        "decorators": [],
                        "name": "__init__",
                        "parameters": [
                            {"annotation": None, "default": None, "name": "self"}
                        ],
                        "returns": "None",
                    }
                ],
            }
        ],
        "functions": [
            {
                "async": False,
                "decorators": [],
                "name": "base_func",
                "parameters": [],
                "returns": None,
            }
        ],
        "cli": [
            {
                "args": ["--verbose"],
                "caller": "parser",
                "keywords": {"action": "store_true"},
                "method": "add_argument",
            }
        ],
    }

    # Branch A adds method to BaseClass, new class AClass, and CLI flag --alpha
    a_data = json.loads(json.dumps(o_data))
    a_data["classes"][0]["methods"].append(
        {
            "async": False,
            "decorators": [],
            "name": "method_a",
            "parameters": [{"annotation": None, "default": None, "name": "self"}],
            "returns": "str",
        }
    )
    a_data["classes"].append(
        {
            "class_name": "AClass",
            "decorators": [],
            "methods": [],
        }
    )
    a_data["cli"].append(
        {
            "args": ["--alpha"],
            "caller": "parser",
            "keywords": {"action": "store_true"},
            "method": "add_argument",
        }
    )

    # Branch B adds function BFunc and CLI flag --beta
    b_data = json.loads(json.dumps(o_data))
    b_data["functions"].append(
        {
            "async": False,
            "decorators": [],
            "name": "b_func",
            "parameters": [],
            "returns": "int",
        }
    )
    b_data["cli"].append(
        {
            "args": ["--beta"],
            "caller": "parser",
            "keywords": {"action": "store_true"},
            "method": "add_argument",
        }
    )

    f_o = tmp_path / "O.json"
    f_a = tmp_path / "A.json"
    f_b = tmp_path / "B.json"

    f_o.write_text(json.dumps(o_data, indent=2))
    f_a.write_text(json.dumps(a_data, indent=2))
    f_b.write_text(json.dumps(b_data, indent=2))

    exit_code = run_json_merge_driver(str(f_o), str(f_a), str(f_b), "test_api.json")
    assert exit_code == 0

    merged = json.loads(f_a.read_text())
    meta, payload = extract_metadata_and_payload(merged)

    # Check payload contents
    class_names = [c["class_name"] for c in payload["classes"]]
    assert "BaseClass" in class_names
    assert "AClass" in class_names

    base_class = next(c for c in payload["classes"] if c["class_name"] == "BaseClass")
    method_names = [m["name"] for m in base_class["methods"]]
    assert "__init__" in method_names
    assert "method_a" in method_names

    func_names = [f["name"] for f in payload["functions"]]
    assert "base_func" in func_names
    assert "b_func" in func_names

    cli_args = [c["args"] for c in payload["cli"]]
    assert ["--verbose"] in cli_args
    assert ["--alpha"] in cli_args
    assert ["--beta"] in cli_args
    assert len(payload["cli"]) == 3

    # Check checksum updated correctly
    computed_cs = compute_payload_checksum(payload)
    assert meta["checksum"] == computed_cs

    # Empty CLI lists on both branches still emit "cli": [] when base_cli was non-empty
    empty_a = json.loads(json.dumps(o_data))
    empty_b = json.loads(json.dumps(o_data))
    empty_a["cli"] = []
    empty_b["cli"] = []
    f_a.write_text(json.dumps(empty_a, indent=2))
    f_b.write_text(json.dumps(empty_b, indent=2))
    assert run_json_merge_driver(str(f_o), str(f_a), str(f_b), "test_api.json") == 0
    _, empty_cli_payload = extract_metadata_and_payload(json.loads(f_a.read_text()))
    assert empty_cli_payload["cli"] == []


def test_contract_breaking_change_detection(tmp_path):
    """Verify that dropping a public signature or required parameter triggers contract breaking errors and non-zero exit."""
    o_data = {
        "_metadata": {"checksum": "123"},
        "classes": [
            {
                "class_name": "CoreClass",
                "decorators": [],
                "methods": [
                    {
                        "async": False,
                        "decorators": [],
                        "name": "essential_method",
                        "parameters": [
                            {"annotation": None, "default": None, "name": "self"}
                        ],
                        "returns": None,
                    }
                ],
            }
        ],
        "functions": [
            {
                "async": False,
                "decorators": [],
                "name": "essential_function",
                "parameters": [
                    {"annotation": "int", "default": None, "name": "req_param"}
                ],
                "returns": None,
            }
        ],
    }

    # Branch A drops essential_method from CoreClass
    a_data = json.loads(json.dumps(o_data))
    a_data["classes"][0]["methods"] = []

    # Branch B is unchanged
    b_data = json.loads(json.dumps(o_data))

    f_o = tmp_path / "O.json"
    f_a = tmp_path / "A.json"
    f_b = tmp_path / "B.json"

    f_o.write_text(json.dumps(o_data, indent=2))
    f_a.write_text(json.dumps(a_data, indent=2))
    f_b.write_text(json.dumps(b_data, indent=2))

    exit_code = run_json_merge_driver(str(f_o), str(f_a), str(f_b), "test_api.json")
    assert exit_code != 0


def test_json_collision_conflict_marker_fallback(tmp_path):
    """Verify that unresolvable AST/JSON collisions trigger conflict markers and exit code 1."""
    o_data = {
        "functions": [
            {
                "async": False,
                "decorators": [],
                "name": "conflicting_function",
                "parameters": [],
                "returns": "str",
            }
        ]
    }

    a_data = json.loads(json.dumps(o_data))
    a_data["functions"][0]["returns"] = "int"

    b_data = json.loads(json.dumps(o_data))
    b_data["functions"][0]["returns"] = "bool"

    f_o = tmp_path / "O.json"
    f_a = tmp_path / "A.json"
    f_b = tmp_path / "B.json"

    f_o.write_text(json.dumps(o_data, indent=2))
    f_a.write_text(json.dumps(a_data, indent=2))
    f_b.write_text(json.dumps(b_data, indent=2))

    exit_code = run_json_merge_driver(str(f_o), str(f_a), str(f_b), "test_api.json")
    assert exit_code == 1

    content = f_a.read_text()
    assert "<<<<<<< OURS" in content
    assert "=======" in content
    assert ">>>>>>> THEIRS" in content


def test_json_invalid_syntax_conflict_marker_fallback(tmp_path):
    """Verify that malformed JSON or existing conflict markers trigger conflict marker fallback and exit code 1."""
    f_o = tmp_path / "O.json"
    f_a = tmp_path / "A.json"
    f_b = tmp_path / "B.json"

    f_o.write_text("{")
    f_a.write_text("invalid json ours <<<<")
    f_b.write_text("invalid json theirs >>>>")

    exit_code = run_json_merge_driver(str(f_o), str(f_a), str(f_b), "test_api.json")
    assert exit_code == 1

    content = f_a.read_text()
    assert "<<<<<<< OURS" in content
    assert "=======" in content
    assert ">>>>>>> THEIRS" in content
    assert "invalid json ours <<<<" in content
    assert "invalid json theirs >>>>" in content


def test_svg_3way_merge_and_conflict_fallback(tmp_path):
    """Verify 3-way SVG merging of additions and fallback to conflict markers on collision."""
    svg_o = '<svg xmlns="http://www.w3.org/2000/svg"><g id="main"></g></svg>'
    svg_a = (
        '<svg xmlns="http://www.w3.org/2000/svg"><g id="main"></g><rect id="r1"/></svg>'
    )
    svg_b = '<svg xmlns="http://www.w3.org/2000/svg"><g id="main"></g><circle id="c1"/></svg>'

    f_o = tmp_path / "O.svg"
    f_a = tmp_path / "A.svg"
    f_b = tmp_path / "B.svg"

    f_o.write_text(svg_o)
    f_a.write_text(svg_a)
    f_b.write_text(svg_b)

    exit_code = run_svg_merge_driver(str(f_o), str(f_a), str(f_b), "tui.svg")
    assert exit_code == 0

    merged_svg = f_a.read_text()
    assert '<rect id="r1"' in merged_svg or 'id="r1"' in merged_svg
    assert '<circle id="c1"' in merged_svg or 'id="c1"' in merged_svg

    # Test SVG conflict fallback on invalid/incompatible SVG
    f_a.write_text("invalid svgours <<<<")
    f_b.write_text("invalid svgtheirs >>>>")
    exit_code = run_svg_merge_driver(str(f_o), str(f_a), str(f_b), "tui.svg")
    assert exit_code == 1

    content = f_a.read_text()
    assert "<<<<<<< OURS" in content
    assert "=======" in content
    assert ">>>>>>> THEIRS" in content


def test_run_git_setup_returns_int_and_uses_uv_run_python(tmp_path):
    """Verify run_git_setup accepts repo_root, returns int exit codes, and configures uv run python drivers."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(
        ["git", "init", "--quiet", "-b", "main"],
        cwd=repo_dir,
        check=True,
    )

    assert run_git_setup(repo_root=repo_dir) == 0

    json_driver = subprocess.run(
        ["git", "config", "--local", "--get", "merge.snapshot-json.driver"],
        capture_output=True,
        text=True,
        cwd=repo_dir,
        check=True,
    ).stdout.strip()
    svg_driver = subprocess.run(
        ["git", "config", "--local", "--get", "merge.snapshot-svg.driver"],
        capture_output=True,
        text=True,
        cwd=repo_dir,
        check=True,
    ).stdout.strip()

    assert (
        json_driver
        == "uv run python scripts/snapshot_merge_driver.py --mode=json %O %A %B %P"
    )
    assert (
        svg_driver
        == "uv run python scripts/snapshot_merge_driver.py --mode=svg %O %A %B %P"
    )

    non_git_dir = tmp_path / "not_a_git_repo"
    non_git_dir.mkdir()
    assert run_git_setup(repo_root=non_git_dir) == 1


def test_cli_setup_command(base_dir):
    """Verify python scripts/snapshot_merge_driver.py --setup registers git config settings."""
    script_path = os.path.join(base_dir, "scripts", "snapshot_merge_driver.py")
    res = subprocess.run(
        [sys.executable, script_path, "--setup"],
        capture_output=True,
        text=True,
        cwd=base_dir,
    )
    assert res.returncode == 0
    assert "Successfully configured snapshot merge drivers" in res.stdout

    check_json = subprocess.run(
        ["git", "config", "--get", "merge.snapshot-json.driver"],
        capture_output=True,
        text=True,
        cwd=base_dir,
    )
    assert check_json.returncode == 0
    assert "snapshot_merge_driver.py" in check_json.stdout

    check_svg = subprocess.run(
        ["git", "config", "--get", "merge.snapshot-svg.driver"],
        capture_output=True,
        text=True,
        cwd=base_dir,
    )
    assert check_svg.returncode == 0
    assert "snapshot_merge_driver.py" in check_svg.stdout


def test_cli_resolver_command(base_dir):
    """Verify python scripts/snapshot_merge_driver.py --cli runs inspection mode cleanly."""
    script_path = os.path.join(base_dir, "scripts", "snapshot_merge_driver.py")
    res = subprocess.run(
        [sys.executable, script_path, "--cli"],
        capture_output=True,
        text=True,
        cwd=base_dir,
    )
    assert res.returncode == 0
    assert "Interactive Snapshot Conflict & Diff Resolver" in res.stdout


def test_cli_help_command(base_dir):
    """Verify python scripts/snapshot_merge_driver.py --help displays literal Git argument specifiers and exits cleanly."""
    script_path = os.path.join(base_dir, "scripts", "snapshot_merge_driver.py")
    res = subprocess.run(
        [sys.executable, script_path, "--help"],
        capture_output=True,
        text=True,
        cwd=base_dir,
    )
    assert res.returncode == 0
    assert "Git Snapshot 3-Way Merge Driver and Conflict Resolver" in res.stdout
    assert "Positional arguments passed by Git: %O %A %B [%P]" in res.stdout
    assert not res.stderr.strip()


def test_cli_no_args_fallback(base_dir):
    """Verify python scripts/snapshot_merge_driver.py without positional arguments displays help output and exits with code 0."""
    script_path = os.path.join(base_dir, "scripts", "snapshot_merge_driver.py")
    res = subprocess.run(
        [sys.executable, script_path],
        capture_output=True,
        text=True,
        cwd=base_dir,
    )
    assert res.returncode == 0
    assert "usage:" in res.stdout.lower()
    assert "Positional arguments passed by Git: %O %A %B [%P]" in res.stdout
    assert not res.stderr.strip()


def test_cli_three_way_merge_honors_deletions_and_in_place_updates(tmp_path):
    """3-way CLI merge honors deletions without resurrection and updates modified args in place."""
    base_data = {
        "_metadata": {"checksum": "base"},
        "cli": [
            {
                "args": ["--dry-run"],
                "caller": "parser_sort",
                "keywords": {"action": "store_true"},
                "method": "add_argument",
            },
            {
                "args": ["paths"],
                "caller": "parser_drop",
                "keywords": {"nargs": "+"},
                "method": "add_argument",
            },
        ],
    }

    # Branch A removes parser_sort --dry-run (moved into shared helper)
    ours_data = {
        "_metadata": {"checksum": "ours"},
        "cli": [
            {
                "args": ["paths"],
                "caller": "parser_drop",
                "keywords": {"nargs": "+"},
                "method": "add_argument",
            },
        ],
    }

    # Branch B updates parser_drop paths nargs to '*' and adds a new flag
    theirs_data = {
        "_metadata": {"checksum": "theirs"},
        "cli": [
            {
                "args": ["--dry-run"],
                "caller": "parser_sort",
                "keywords": {"action": "store_true"},
                "method": "add_argument",
            },
            {
                "args": ["paths"],
                "caller": "parser_drop",
                "keywords": {"default": [], "nargs": "*"},
                "method": "add_argument",
            },
            {
                "args": ["--tui"],
                "caller": "parent",
                "keywords": {"action": "store_true"},
                "method": "add_argument",
            },
        ],
    }

    f_o = tmp_path / "O.json"
    f_a = tmp_path / "A.json"
    f_b = tmp_path / "B.json"
    f_o.write_text(json.dumps(base_data, indent=2), encoding="utf-8")
    f_a.write_text(json.dumps(ours_data, indent=2), encoding="utf-8")
    f_b.write_text(json.dumps(theirs_data, indent=2), encoding="utf-8")

    rc = run_json_merge_driver(str(f_o), str(f_a), str(f_b), "cli/main.json")
    assert rc == 0

    merged = json.loads(f_a.read_text(encoding="utf-8"))
    meta, payload = extract_metadata_and_payload(merged)
    assert payload["cli"] == [
        {
            "args": ["paths"],
            "caller": "parser_drop",
            "keywords": {"default": [], "nargs": "*"},
            "method": "add_argument",
        },
        {
            "args": ["--tui"],
            "caller": "parent",
            "keywords": {"action": "store_true"},
            "method": "add_argument",
        },
    ]
    assert meta["checksum"] == compute_payload_checksum(payload)


def test_cli_three_way_merge_fails_closed_on_modify_modify_and_modify_delete(tmp_path):
    """3-way CLI merge emits conflict markers when both branches mutate or delete+modify the same arg."""
    base_data = {
        "_metadata": {"checksum": "base"},
        "cli": [
            {
                "args": ["paths"],
                "caller": "parser_drop",
                "keywords": {"nargs": "+"},
                "method": "add_argument",
            }
        ],
    }

    # 1. Modify/modify conflict
    ours_mod = {
        "_metadata": {"checksum": "ours"},
        "cli": [
            {
                "args": ["paths"],
                "caller": "parser_drop",
                "keywords": {"nargs": "?"},
                "method": "add_argument",
            }
        ],
    }
    theirs_mod = {
        "_metadata": {"checksum": "theirs"},
        "cli": [
            {
                "args": ["paths"],
                "caller": "parser_drop",
                "keywords": {"nargs": "*"},
                "method": "add_argument",
            }
        ],
    }

    f_o = tmp_path / "O.json"
    f_a = tmp_path / "A.json"
    f_b = tmp_path / "B.json"
    f_o.write_text(json.dumps(base_data, indent=2), encoding="utf-8")
    f_a.write_text(json.dumps(ours_mod, indent=2), encoding="utf-8")
    f_b.write_text(json.dumps(theirs_mod, indent=2), encoding="utf-8")

    assert run_json_merge_driver(str(f_o), str(f_a), str(f_b), "cli/main.json") == 1
    assert "<<<<<<<" in f_a.read_text(encoding="utf-8")

    # 2. Modify/delete conflict
    ours_del = {"_metadata": {"checksum": "ours_del"}, "cli": []}
    f_a.write_text(json.dumps(ours_del, indent=2), encoding="utf-8")
    assert run_json_merge_driver(str(f_o), str(f_a), str(f_b), "cli/main.json") == 1
    assert "<<<<<<<" in f_a.read_text(encoding="utf-8")
