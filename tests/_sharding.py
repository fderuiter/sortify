"""Deterministic, duration-aware, group-aware pytest sharding helpers.

Groups collected test items by their ``pytest.mark.xdist_group`` name (when
present) or by their module path, then assigns buckets to 1-based shards using
deterministic longest-processing-time-first (LPT) greedy balancing by estimated
or measured duration weight.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

# Textual TUI xdist_groups execute serially per group and average ~8x slower
# per test item than standard pure-Python unit tests.
TUI_GROUP_ITEM_WEIGHT = 8.0

# Calibrated per-item duration weights for known heavy integration/pipeline
# buckets and ultra-fast parametrized unit buckets so 4-way CI sharding
# minimizes wall-clock skew without requiring a stateful duration cache.
DEFAULT_BUCKET_ITEM_WEIGHTS: Mapping[str, float] = {
    "xdist_group:cli_subcommands": 3.0,
    "module:tests/test_docs_pipeline.py": 2.5,
    "module:tests/test_validate_architecture.py": 2.5,
    "module:tests/test_remediate_vulnerabilities.py": 2.5,
    "module:tests/test_build_script_guard.py": 2.5,
    "module:tests/test_ci_workflow.py": 2.5,
    "module:tests/test_security_advisory.py": 2.0,
    "module:tests/test_offline_local_hooks.py": 2.0,
    "module:tests/test_risk_classifier.py": 2.0,
    "module:tests/test_workflow_pinning.py": 0.35,
    "module:tests/test_shared_cli_parsers_and_demos.py": 0.25,
}


def validate_shard_options(
    shard_index: int | None,
    shard_count: int | None,
) -> tuple[int, int] | None:
    """Validate ``--shard-index`` and ``--shard-count`` CLI options.

    Returns ``None`` when neither option is specified (sharding disabled), or a
    validated ``(shard_index, shard_count)`` pair. Raises ``ValueError`` if the
    combination is invalid.
    """
    if shard_index is None and shard_count is None:
        return None
    if shard_index is None or shard_count is None:
        msg = "--shard-index and --shard-count must be provided together."
        raise ValueError(msg)
    if shard_count < 1:
        msg = f"--shard-count must be >= 1, got {shard_count}."
        raise ValueError(msg)
    if shard_index < 1 or shard_index > shard_count:
        msg = f"--shard-index must be between 1 and {shard_count}, got {shard_index}."
        raise ValueError(msg)
    return shard_index, shard_count


def shard_bucket_key(item: Any) -> str:
    """Return the deterministic sharding bucket key for a pytest item.

    Items carrying ``pytest.mark.xdist_group`` are grouped by their group name
    so every test in an ``xdist_group`` stays on the same shard. All other items
    are grouped by their nodeid module path (forward-slash normalized).
    """
    marker = item.get_closest_marker("xdist_group")
    if marker is not None:
        group_name = marker.kwargs.get("name")
        if not group_name and marker.args:
            group_name = marker.args[0]
        if group_name:
            return f"xdist_group:{group_name}"
    module_path = str(item.nodeid).split("::", 1)[0].replace("\\", "/")
    return f"module:{module_path}"


def load_shard_durations(path: Path | str) -> dict[str, float]:
    """Load optional recorded bucket durations (in seconds) from a JSON file.

    Invalid, non-positive, or non-numeric entries are ignored so callers fall
    back safely to calibrated heuristic weights.
    """
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        msg = f"Expected JSON object mapping bucket keys to durations in {path}."
        raise ValueError(msg)
    durations: dict[str, float] = {}
    for key, value in raw.items():
        if (
            isinstance(key, str)
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value > 0
        ):
            durations[key] = float(value)
    return durations


def estimate_bucket_weight(
    bucket: str,
    count: int,
    bucket_durations: Mapping[str, float] | None = None,
) -> float:
    """Compute the scheduling weight for a sharding bucket.

    Prefers an explicit measured duration from ``bucket_durations`` when
    present; otherwise scales ``count`` by calibrated per-item duration weights.
    """
    if bucket_durations is not None:
        measured = bucket_durations.get(bucket)
        if measured is not None and measured > 0:
            return float(measured)
    if bucket.startswith("xdist_group:tui_"):
        return count * TUI_GROUP_ITEM_WEIGHT
    per_item = DEFAULT_BUCKET_ITEM_WEIGHTS.get(bucket, 1.0)
    return count * per_item


def assign_buckets_to_shards(
    bucket_weights: Mapping[str, int | float],
    shard_count: int,
) -> dict[str, int]:
    """Assign each bucket to a 1-based shard index using two-phase greedy LPT balancing.

    ``xdist_group:tui_*`` buckets are placed first by descending weight (with
    alphabetical bucket-key tie-breaking) so serially-executed Textual TUI
    groups stay evenly distributed across shards regardless of non-TUI module
    test count changes. All remaining buckets are then placed onto the same
    shard loads by descending weight to keep overall shard weights balanced.
    """
    if shard_count < 1:
        msg = f"shard_count must be >= 1, got {shard_count}."
        raise ValueError(msg)

    shard_loads = [0.0] * shard_count
    assignments: dict[str, int] = {}

    sorted_buckets = sorted(
        bucket_weights.items(),
        key=lambda pair: (
            0 if pair[0].startswith("xdist_group:tui_") else 1,
            -float(pair[1]),
            pair[0],
        ),
    )
    for bucket, weight in sorted_buckets:
        target_idx = min(range(shard_count), key=lambda idx: (shard_loads[idx], idx))
        assignments[bucket] = target_idx + 1
        shard_loads[target_idx] += float(weight)

    return assignments


def select_shard_items[T](
    items: Sequence[T],
    shard_index: int,
    shard_count: int,
    *,
    bucket_durations: Mapping[str, float] | None = None,
) -> tuple[list[T], list[T]]:
    """Partition ``items`` into ``(selected, deselected)`` for ``shard_index``.

    Preserves the relative order of items within both returned lists.
    """
    validate_shard_options(shard_index, shard_count)
    if shard_count == 1:
        return list(items), []

    item_buckets = [shard_bucket_key(item) for item in items]
    bucket_counts = Counter(item_buckets)
    bucket_weights = {
        bucket: estimate_bucket_weight(bucket, count, bucket_durations)
        for bucket, count in bucket_counts.items()
    }
    bucket_to_shard = assign_buckets_to_shards(bucket_weights, shard_count)

    selected: list[T] = []
    deselected: list[T] = []
    for item, bucket in zip(items, item_buckets, strict=True):
        if bucket_to_shard[bucket] == shard_index:
            selected.append(item)
        else:
            deselected.append(item)
    return selected, deselected
