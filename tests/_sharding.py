"""Deterministic, group-aware pytest sharding helpers.

Groups collected test items by their ``pytest.mark.xdist_group`` name (when
present) or by their module path, then assigns buckets to 1-based shards using
deterministic greedy balancing by test count.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from typing import Any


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


def assign_buckets_to_shards(
    bucket_counts: dict[str, int],
    shard_count: int,
) -> dict[str, int]:
    """Assign each bucket to a 1-based shard index using greedy load balancing.

    Buckets are ordered by descending item count with alphabetical bucket-key
    tie-breaking, and each bucket is placed onto the shard with the lowest
    current total (breaking ties by lowest shard index).
    """
    if shard_count < 1:
        msg = f"shard_count must be >= 1, got {shard_count}."
        raise ValueError(msg)

    shard_loads = [0] * shard_count
    assignments: dict[str, int] = {}

    sorted_buckets = sorted(
        bucket_counts.items(),
        key=lambda pair: (-pair[1], pair[0]),
    )
    for bucket, count in sorted_buckets:
        target_idx = min(range(shard_count), key=lambda idx: (shard_loads[idx], idx))
        assignments[bucket] = target_idx + 1
        shard_loads[target_idx] += count

    return assignments


def select_shard_items[T](
    items: Sequence[T],
    shard_index: int,
    shard_count: int,
) -> tuple[list[T], list[T]]:
    """Partition ``items`` into ``(selected, deselected)`` for ``shard_index``.

    Preserves the relative order of items within both returned lists.
    """
    validate_shard_options(shard_index, shard_count)
    if shard_count == 1:
        return list(items), []

    item_buckets = [shard_bucket_key(item) for item in items]
    bucket_counts = dict(Counter(item_buckets))
    bucket_to_shard = assign_buckets_to_shards(bucket_counts, shard_count)

    selected: list[T] = []
    deselected: list[T] = []
    for item, bucket in zip(items, item_buckets, strict=True):
        if bucket_to_shard[bucket] == shard_index:
            selected.append(item)
        else:
            deselected.append(item)
    return selected, deselected
