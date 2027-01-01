"""Map an exact tracked path to declared audit responsibilities at a pinned ref."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping

from menhir.domain.impact import Reference, SnapshotAdapter, reverse_impact

from .evidence import load_records
from .inventory import Inventory, prefetch_tracked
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


def audit_impact(inventory: Inventory, path: str) -> dict:
    if not inventory.ref:
        raise ValueError("Pin a Git revision with --ref HEAD before blast-radius")
    registry = load_registry(inventory)
    prefetch_tracked(inventory, inventory.source_python())
    records = load_records(inventory)
    if validate_registry(inventory) or records.load_diags:
        raise ValueError(
            "Invalid audit registry or evidence. Run validate and report first."
        )
    adapter = audit_adapter(
        inventory.ref,
        inventory.tracked,
        registry.units_by_id,
        (record.data for record in records.records if record.data is not None),
    )
    answer = reverse_impact(adapter, path, examples=100)
    for witness in answer.get("witnesses", []):
        witness["caller"] = witness["caller"].removeprefix("\0")
        witness["path"][0]["key"] = witness["caller"]
    answer["note"] = "Declared links only. Run report to determine review freshness."
    return answer
