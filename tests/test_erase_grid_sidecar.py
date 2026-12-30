"""Offline erasure-grid checks for the SQLite sidecar planters (#895 unit 3).

Builds a real temp sidecar, plants every CONTENT_COLUMNS entry with ``plant_sidecar``,
scans with ``tests/_erasure_canary.py`` and drives the real registry purge the coordinator
calls for a memory subject and a namespace subject.
"""

from __future__ import annotations

import re
import sqlite3
import uuid as uuidlib

import pytest

from menhir.infrastructure.telemetry.erasure_inventory import CONTENT_COLUMNS
from menhir.infrastructure.telemetry.erasure_purge import ErasureSubjects, purge_content
from tests._erase_grid import (
    ERASE_KINDS,
    SIDECAR_BOX_ROWS,
    SIDECAR_PLANTERS,
    GridCtx,
    Gap,
    Kept,
    Undecided,
    outcome_for,
    plant_sidecar,
)
from tests._erasure_canary import find_markers, sqlite_records
from tests._sidecar_fixture import build_sidecar

pytestmark = [pytest.mark.unit]

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def _ctx(namespace: str = "grid-ns", tag: str = "") -> GridCtx:
    return GridCtx(
        namespace=namespace,
        memory_uuid=str(uuidlib.uuid4()),
        entity_uuid=str(uuidlib.uuid4()),
        other_namespace=f"{namespace}-other",
        tag=tag,
    )


def _marker_key(record) -> object:
    if isinstance(record.marker, bytes):
        return ("bytes", record.marker)
    return ("text", str(record.marker))


def _hits(records, marker):
    return find_markers(records, marker)


def _assert_marker_at_record(records, record) -> None:
    hits = _hits(records, record.marker)
    assert hits, f"marker {record.marker!r} for {record.box_row} was not planted"
    assert len(hits) == 1, (record, hits)
    hit = hits[0]
    assert (hit.where, hit.prop) == (record.holder, record.property), (record, hit)
    assert hit.key == str(record.rowid), (record, hit)
    assert record.location == f"{record.holder}:{record.rowid}:{record.property}"


def test_planter_registry_covers_every_content_column() -> None:
    expected = {(entry.table, entry.column) for entry in CONTENT_COLUMNS}
    boxes = {(table, column) for table, _disc, column in SIDECAR_BOX_ROWS}
    assert expected == boxes == set(SIDECAR_PLANTERS)
    assert all(callable(planter) for planter in SIDECAR_PLANTERS.values())


@pytest.mark.parametrize("erase_kind", ERASE_KINDS)
def test_plant_sidecar_every_marker_is_exactly_at_its_box(tmp_path, erase_kind) -> None:
    build_sidecar(tmp_path)
    db_path = tmp_path / "t.db"
    ctx = _ctx()
    batch = plant_sidecar(db_path, ctx, erase_kind)

    boxes = {record.box_row for record in batch.records}
    assert {("sidecar", table, "", column) for table, _disc, column in SIDECAR_BOX_ROWS} <= boxes
    assert any(record.variant == "control" for record in batch.records)
    assert batch.survivor_keys == tuple(dict.fromkeys(r.box_row for r in batch.records))

    seen: set[object] = set()
    for record in batch.records:
        key = _marker_key(record)
        assert key not in seen, record
        seen.add(key)
        if isinstance(record.marker, str):
            assert record.marker.isalnum(), record.marker
            assert not _UUID_RE.match(record.marker), record.marker
            assert record.marker != str(record.uuid), record.marker
    records = sqlite_records(db_path)
    for record in batch.records:
        _assert_marker_at_record(records, record)

    survivor_ctx = _ctx(namespace="grid-survivor-ns", tag="surv")
    survivor_batch = plant_sidecar(db_path, survivor_ctx, erase_kind)
    survivor_rows = sqlite_records(db_path)
    for record in survivor_batch.records:
        key = _marker_key(record)
        assert key not in seen, record
        seen.add(key)
        _assert_marker_at_record(survivor_rows, record)
    assert survivor_batch.survivor_keys == tuple(
        dict.fromkeys(record.box_row for record in survivor_batch.records)
    )


def _purge_subjects(ctx: GridCtx, erase_kind: str) -> ErasureSubjects:
    if erase_kind in ("namespace", "namespace_after_loss"):
        frozen = frozenset({ctx.memory_uuid, ctx.entity_uuid})
        return ErasureSubjects(
            node_uuids=frozen,
            episode_uuids=frozen,
            namespaces=frozenset({ctx.namespace}),
        )
    target = ctx.entity_uuid if erase_kind == "entity" else ctx.memory_uuid
    frozen = frozenset({target})
    return ErasureSubjects(node_uuids=frozen, episode_uuids=frozen)


@pytest.mark.parametrize("erase_kind", ERASE_KINDS)
def test_real_purge_leaves_exactly_the_kept_and_known_gap_sidecar_boxes(tmp_path, erase_kind) -> None:
    build_sidecar(tmp_path)
    db_path = tmp_path / "t.db"
    ctx = _ctx()
    batch = plant_sidecar(db_path, ctx, erase_kind)
    control = [record for record in batch.records if record.variant == "control"]
    assert control

    conn = sqlite3.connect(str(db_path))
    try:
        result = purge_content(conn, _purge_subjects(ctx, erase_kind))
        conn.commit()
    finally:
        conn.close()

    records = sqlite_records(db_path)
    assert not _hits(records, control[0].marker), "the purge control row survived"

    still_found: set[tuple[str, str, str, str]] = set()
    for record in batch.records:
        if record.variant == "control":
            continue
        if _hits(records, record.marker):
            still_found.add(record.box_row)
    outcomes = {
        ("sidecar", table, "", column): outcome_for(
            "sidecar", table, "", column, erase_kind, "neo4j"
        )
        for table, _disc, column in SIDECAR_BOX_ROWS
    }
    # A known gap survives the purge just as kept text does, until its fix removes the entry.
    expected_left = {
        box for box, outcome in outcomes.items() if isinstance(outcome, (Kept, Gap))
    }
    # Text a purge leaves is never silent: the reply lists its column as not covered.
    assert sorted(result.skipped_no_subjects) == sorted(
        f"{table}.{column}" for _store, table, _disc, column in expected_left
    )
    undecided = {box for box, outcome in outcomes.items() if isinstance(outcome, Undecided)}
    decided_found = still_found - undecided
    mismatches = []
    for box in sorted(decided_found ^ expected_left):
        expected = outcomes[box].kind
        found = "still found" if box in decided_found else "not found"
        mismatches.append((box, expected, found))
    undecided_status = [
        (box, "still found" if box in still_found else "not found") for box in sorted(undecided)
    ]
    assert decided_found == expected_left, (
        f"purge mismatch ({erase_kind}): {mismatches}; "
        f"UNDECIDED: {undecided_status}"
    )
