"""Map an exact tracked path to declared audit responsibilities at a pinned ref."""

from __future__ import annotations

import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping

from menhir.domain.impact import Reference, SnapshotAdapter, reverse_impact

from .evidence import load_records
from .inventory import Inventory, _git_bytes, prefetch_tracked
from .registry import load_registry, validate_registry


def audit_adapter(
    revision: str,
    paths: Iterable[str],
    units: Mapping[str, dict],
    reviews: Iterable[dict],
) -> SnapshotAdapter:
    """Separate unit IDs from path keys. A review citation is not an ownership claim."""
    keys = set(paths)
    reasons: dict[tuple[str, str], set[str]] = defaultdict(set)
    for unit_id, unit in units.items():
        for role in ("owns", "watches", "tests"):
            for path in unit[role]:
                if path in keys:
                    reasons[unit_id, path].add(role)
    rows = list(reviews)
    replaced = {r.get("supersedes_review_uuid") for r in rows}
    for row in rows:
        unit_id = row.get("unit")
        if unit_id not in units or row.get("review_uuid") in replaced:
            continue
        for item in row["evidence"]["files"]:
            if item["path"] in keys:
                reasons[unit_id, item["path"]].add("evidence")
    # NUL cannot be part of a Git path. Keep file keys and unit IDs disjoint.
    unit_keys = {key: "\0" + key for key in units}
    return SnapshotAdapter(
        scope="declared audit responsibilities and unsuperseded review citations",
        revision=revision,
        keys=keys.union(unit_keys.values()),
        references=(
            Reference(unit_keys[unit], path, ", ".join(sorted(roles)))
            for (unit, path), roles in sorted(reasons.items())
        ),
        complete=True,
    )


def _pinned_adapter(inventory: Inventory) -> SnapshotAdapter:
    if not inventory.ref:
        raise ValueError("Pin a Git revision with --ref HEAD before blast-radius")
    registry = load_registry(inventory)
    prefetch_tracked(inventory, inventory.source_python())
    records = load_records(inventory)
    if validate_registry(inventory) or records.load_diags:
        raise ValueError(
            "Invalid audit registry or evidence. Run validate and report first."
        )
    return audit_adapter(
        inventory.ref,
        inventory.tracked,
        registry.units_by_id,
        (record.data for record in records.records if record.data is not None),
    )


def _test_history(inventory: Inventory, revision: str, files: dict) -> dict[str, list[int]]:
    """Record relative positions only. No commit metadata goes into the snapshot."""
    paths = {
        path for path, units in files.items()
        if any("owns" in roles or "tests" in roles for roles in units.values())
    }
    raw = _git_bytes(inventory.root, [
        "log", "--no-merges", "-5000", "--no-renames", "--format=%x00", "-z", "--name-only", revision, "--",
    ])
    history: dict[str, list[int]] = defaultdict(list)
    # Git emits two NULs for the header and one LF before the first name.
    # NUL separators keep embedded newlines and non-ASCII paths unambiguous.
    for position, block in enumerate(raw.split(b"\0\0\n")[1:]):
        for name in block.rstrip(b"\0").split(b"\0"):
            path = name.decode("utf-8", errors="surrogateescape")
            if path in paths:
                history[path].append(position)
    return dict(history)


def export_impact(inventory: Inventory, *, test_history: bool = False) -> dict:
    """Include isolated files so an absent path never implies zero links."""
    adapter = _pinned_adapter(inventory)
    files: dict[str, dict[str, list[str]]] = {path: {} for path in inventory.tracked}
    for edge in adapter.incoming(list(files), sys.maxsize):
        files[edge.dependency][edge.caller.removeprefix("\0")] = edge.relation.split(", ")
    result = {"schema": 1, "revision": adapter.revision, "files": files}
    if test_history:
        result["test_history"] = _test_history(inventory, adapter.revision, files)
    return result


def audit_impact(inventory: Inventory, path: str) -> dict:
    adapter = _pinned_adapter(inventory)
    answer = reverse_impact(adapter, path, examples=100)
    for witness in answer.get("witnesses", []):
        witness["caller"] = witness["caller"].removeprefix("\0")
        witness["path"][0]["key"] = witness["caller"]
    answer["note"] = "Declared links only. Run report to determine review freshness."
    return answer
