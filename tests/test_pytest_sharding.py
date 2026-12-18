"""Unit and collection tests for deterministic, group-aware pytest sharding."""

from __future__ import annotations

import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from tests._sharding import (
    assign_buckets_to_shards,
    select_shard_items,
    shard_bucket_key,
    validate_shard_options,
)


@dataclass
class _FakeMarker:
    args: tuple[Any, ...] = ()
    kwargs: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.kwargs is None:
            self.kwargs = {}


class _FakeItem:
    def __init__(self, nodeid: str, xdist_group: _FakeMarker | None = None) -> None:
        self.nodeid = nodeid
        self._xdist_group = xdist_group

    def get_closest_marker(self, name: str) -> Any:
        if name == "xdist_group":
            return self._xdist_group
        return None


def test_validate_shard_options_cases() -> None:
    """Verify option validation accepts omitted or valid 1-based pairs and rejects invalid inputs."""
    assert validate_shard_options(None, None) is None
    assert validate_shard_options(1, 1) == (1, 1)
    assert validate_shard_options(3, 4) == (3, 4)

    with pytest.raises(ValueError, match="must be provided together"):
        validate_shard_options(1, None)
    with pytest.raises(ValueError, match="must be provided together"):
        validate_shard_options(None, 4)
    with pytest.raises(ValueError, match="--shard-count must be >= 1"):
        validate_shard_options(1, 0)
    with pytest.raises(ValueError, match="between 1 and 4"):
        validate_shard_options(0, 4)
    with pytest.raises(ValueError, match="between 1 and 4"):
        validate_shard_options(5, 4)


def test_shard_bucket_key_prefers_xdist_group_then_module() -> None:
    """Verify xdist_group markers (keyword and positional) take precedence over module path."""
    kw_item = _FakeItem(
        "tests/test_tui.py::test_a",
        _FakeMarker(kwargs={"name": "tui_core"}),
    )
    pos_item = _FakeItem(
        "tests/test_other.py::test_b",
        _FakeMarker(args=("tui_modals",)),
    )
    plain_item = _FakeItem("tests/test_plain.py::TestCls::test_c")
    win_item = _FakeItem(r"tests\sub\test_win.py::test_d")

    assert shard_bucket_key(kw_item) == "xdist_group:tui_core"
    assert shard_bucket_key(pos_item) == "xdist_group:tui_modals"
    assert shard_bucket_key(plain_item) == "module:tests/test_plain.py"
    assert shard_bucket_key(win_item) == "module:tests/sub/test_win.py"


def test_assign_buckets_to_shards_is_deterministic_and_balanced() -> None:
    """Verify greedy assignment is deterministic and balances bucket counts across shards."""
    bucket_counts = {
        "xdist_group:tui_core": 97,
        "xdist_group:tui_onboarding": 96,
        "module:tests/test_a.py": 80,
        "module:tests/test_b.py": 70,
        "module:tests/test_c.py": 50,
        "module:tests/test_d.py": 45,
        "module:tests/test_e.py": 40,
        "module:tests/test_f.py": 22,
    }
    first = assign_buckets_to_shards(bucket_counts, 4)
    second = assign_buckets_to_shards(dict(reversed(list(bucket_counts.items()))), 4)
    assert first == second

    loads = [0, 0, 0, 0]
    for bucket, count in bucket_counts.items():
        shard = first[bucket]
        assert 1 <= shard <= 4
        loads[shard - 1] += count
    assert sum(loads) == sum(bucket_counts.values())
    assert max(loads) - min(loads) <= 25


def test_assign_buckets_to_shards_balances_small_tui_groups_before_non_tui_modules() -> (
    None
):
    """Verify non-TUI module weights cannot push small TUI xdist_groups onto TUI-heavy shards."""
    bucket_weights = {
        "xdist_group:tui_a": 1000.0,
        "xdist_group:tui_b": 800.0,
        "module:tests/test_heavy_unit.py": 250.0,
        "xdist_group:tui_small_1": 136.0,
        "xdist_group:tui_small_2": 64.0,
    }
    assignments = assign_buckets_to_shards(bucket_weights, 2)
    # Without TUI-first LPT, test_heavy_unit (250) would land on tui_b's shard (800 -> 1050),
    # forcing both small TUI groups onto tui_a's already heavier shard (1000 -> 1200).
    assert assignments["xdist_group:tui_a"] != assignments["xdist_group:tui_b"]
    assert assignments["xdist_group:tui_small_1"] == assignments["xdist_group:tui_b"]
    assert assignments["xdist_group:tui_small_2"] == assignments["xdist_group:tui_b"]


def test_select_shard_items_partition_complete_disjoint_and_group_intact() -> None:
    """Verify synthetic items partition cleanly with zero overlap and intact xdist_groups."""
    items: list[_FakeItem] = []
    for i in range(12):
        items.append(
            _FakeItem(
                f"tests/test_tui_{i % 3}.py::test_grp_a_{i}",
                _FakeMarker(kwargs={"name": "tui_group_a"}),
            )
        )
    for i in range(8):
        items.append(
            _FakeItem(
                f"tests/test_tui_{i % 2}.py::test_grp_b_{i}",
                _FakeMarker(args=("tui_group_b",)),
            )
        )
    for mod in range(10):
        for t in range(5):
            items.append(_FakeItem(f"tests/test_mod_{mod}.py::test_{t}"))

    seen: list[str] = []
    group_shards: dict[str, set[int]] = defaultdict(set)
    for shard_idx in range(1, 5):
        selected, deselected = select_shard_items(items, shard_idx, 4)
        assert len(selected) + len(deselected) == len(items)
        for item in selected:
            seen.append(item.nodeid)
            key = shard_bucket_key(item)
            if key.startswith("xdist_group:"):
                group_shards[key].add(shard_idx)

    assert len(seen) == len(items)
    assert set(seen) == {item.nodeid for item in items}
    for group_key, shards in group_shards.items():
        assert len(shards) == 1, f"{group_key} was split across shards {shards}"


def _collect_nodeids_and_groups(
    extra_args: list[str],
) -> tuple[list[str], dict[str, str]]:
    """Run pytest --collect-only in a subprocess and return collected nodeids and xdist_group map."""
    script = """
import json
import sys
import pytest
from tests._sharding import shard_bucket_key

class Collector:
    def __init__(self):
        self.nodeids = []
        self.groups = {}

    def pytest_collection_finish(self, session):
        for item in session.items:
            self.nodeids.append(item.nodeid)
            key = shard_bucket_key(item)
            if key.startswith("xdist_group:"):
                self.groups[item.nodeid] = key

collector = Collector()
rc = pytest.main(sys.argv[1:], plugins=[collector])
print("__SHARD_JSON__" + json.dumps({"rc": rc, "nodeids": collector.nodeids, "groups": collector.groups}))
"""
    res = subprocess.run(
        [sys.executable, "-c", script, *extra_args],
        cwd=Path(__file__).resolve().parent.parent,
        capture_output=True,
        text=True,
        check=True,
    )
    marker = "__SHARD_JSON__"
    json_line = next(
        line[len(marker) :]
        for line in reversed(res.stdout.splitlines())
        if line.startswith(marker)
    )
    import json

    payload = json.loads(json_line)
    assert payload["rc"] == 0, f"Collection failed: {res.stdout}\n{res.stderr}"
    return payload["nodeids"], payload["groups"]


def test_real_non_slow_collection_partitions_completely_across_four_shards() -> None:
    """Verify collecting non-slow tests across 4 shards covers 100% with zero overlap and intact xdist_groups."""
    base_args = [
        "--collect-only",
        "-q",
        "-n0",
        "-m",
        "not slow",
        "tests/",
    ]
    all_nodeids, all_groups = _collect_nodeids_and_groups(base_args)
    assert len(all_nodeids) > 1000, "Expected full non-slow test suite"
    assert len(set(all_groups.values())) >= 5, "Expected multiple xdist_group buckets"

    shard_sets: list[set[str]] = []
    group_to_shards: dict[str, set[int]] = defaultdict(set)

    for shard_idx in range(1, 5):
        shard_nodeids, shard_groups = _collect_nodeids_and_groups(
            [*base_args, f"--shard-index={shard_idx}", "--shard-count=4"]
        )
        shard_set = set(shard_nodeids)
        assert len(shard_set) == len(shard_nodeids), (
            f"Duplicate nodeids within shard {shard_idx}"
        )
        assert len(shard_set) > 0, f"Shard {shard_idx} collected zero tests"
        shard_sets.append(shard_set)
        for nodeid, group_key in shard_groups.items():
            assert all_groups.get(nodeid) == group_key
            group_to_shards[group_key].add(shard_idx)

    # Zero overlap across all pairs of shards
    for i in range(len(shard_sets)):
        for j in range(i + 1, len(shard_sets)):
            overlap = shard_sets[i] & shard_sets[j]
            assert not overlap, (
                f"Shards {i + 1} and {j + 1} overlap on {len(overlap)} tests"
            )

    # Exact 100% union coverage
    union = set().union(*shard_sets)
    assert union == set(all_nodeids), (
        f"Union mismatch: missing={len(set(all_nodeids) - union)}, "
        f"extra={len(union - set(all_nodeids))}"
    )

    # Every xdist_group remains intact on exactly one shard
    for group_key, shards in sorted(group_to_shards.items()):
        assert len(shards) == 1, f"{group_key} split across shards {sorted(shards)}"

    # Duration-aware balancing spreads TUI xdist_groups evenly across the 4 shards
    tui_counts_per_shard = [0, 0, 0, 0]
    for group_key, shards in group_to_shards.items():
        if group_key.startswith("xdist_group:tui_"):
            shard_idx = next(iter(shards))
            tui_counts_per_shard[shard_idx - 1] += sum(
                1 for gid in all_groups.values() if gid == group_key
            )
    assert max(tui_counts_per_shard) - min(tui_counts_per_shard) <= 40, (
        f"TUI xdist_group items imbalanced across shards: {tui_counts_per_shard}"
    )


def test_duration_weighted_sharding_and_durations_file_loading(tmp_path: Path) -> None:
    """Verify measured durations file overrides heuristics and balances shard weights."""
    import json

    from tests._sharding import estimate_bucket_weight, load_shard_durations

    durations_path = tmp_path / "durations.json"
    durations_path.write_text(
        json.dumps(
            {
                "module:tests/test_heavy_a.py": 120.5,
                "module:tests/test_heavy_b.py": 115.0,
                "module:tests/test_ignored_zero.py": 0,
                "module:tests/test_ignored_bool.py": True,
            }
        ),
        encoding="utf-8",
    )
    loaded = load_shard_durations(durations_path)
    assert loaded == {
        "module:tests/test_heavy_a.py": 120.5,
        "module:tests/test_heavy_b.py": 115.0,
    }
    assert estimate_bucket_weight("module:tests/test_heavy_a.py", 2, loaded) == 120.5
    assert estimate_bucket_weight(
        "xdist_group:tui_core", 10, loaded
    ) > estimate_bucket_weight("module:tests/test_plain.py", 10, loaded)

    items = [
        _FakeItem("tests/test_heavy_a.py::test_1"),
        _FakeItem("tests/test_heavy_b.py::test_1"),
        _FakeItem("tests/test_fast_1.py::test_1"),
        _FakeItem("tests/test_fast_2.py::test_1"),
    ]
    s1, _ = select_shard_items(items, 1, 2, bucket_durations=loaded)
    s2, _ = select_shard_items(items, 2, 2, bucket_durations=loaded)
    s1_ids = {i.nodeid for i in s1}
    s2_ids = {i.nodeid for i in s2}
    # The two heavy buckets must be placed on opposite shards
    assert ("tests/test_heavy_a.py::test_1" in s1_ids) != (
        "tests/test_heavy_b.py::test_1" in s1_ids
    )
    assert s1_ids | s2_ids == {i.nodeid for i in items}
    assert s1_ids.isdisjoint(s2_ids)
