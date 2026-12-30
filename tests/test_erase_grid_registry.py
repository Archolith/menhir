"""Offline checks for the erase grid registry and graph planters (#895)."""

from __future__ import annotations

import json
import re
import uuid as uuidlib
from typing import Any

import pytest

from menhir.infrastructure.telemetry.erasure_inventory import CONTENT_COLUMNS
from tests._erase_grid import (
    ENGINES,
    ERASE_KINDS,
    GRAPH_BOX_ROWS,
    SIDECAR_BOX_ROWS,
    SIDECAR_PLANTERS,
    Gap,
    GridCtx,
    Gone,
    Kept,
    NotApplicable,
    PlantRecord,
    Undecided,
    box_outcomes,
    combine_failure_report,
    compare_erase_scan,
    plant_graph,
    prepare_namespace_after_loss,
    remove_absent_target,
    survivor_problems,
)
from tests._erasure_canary import GraphRecord

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_JSON_PROPS = frozenset({"attributes", "candidate_structured", "value_json", "merge_audit"})


class _RecordingRepo:
    """Fake repo: records every Cypher call, returns empty results."""

    cypher_engine = "neo4j"

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return []


class _RecordingFalkorRepo(_RecordingRepo):
    cypher_engine = "falkor"


def _ctx(namespace: str = "grid-ns", tag: str = "") -> GridCtx:
    return GridCtx(
        namespace=namespace,
        memory_uuid=str(uuidlib.uuid4()),
        entity_uuid=str(uuidlib.uuid4()),
        other_namespace=f"{namespace}-other",
        tag=tag,
    )


def _marker_key(record: Any) -> Any:
    if record.value_kind == "vector":
        return ("vector", tuple(float(x) for x in record.marker))
    return (record.value_kind, str(record.marker))


def test_registry_rows_match_inventories_and_have_no_duplicates() -> None:
    from menhir.infrastructure.graph_text_inventory import GRAPH_TEXT_INVENTORY

    expected_graph = {
        (holder.name, holder.discriminator, prop)
        for holder in GRAPH_TEXT_INVENTORY
        for prop in holder.text_properties
    }
    expected_sidecar = {(column.table, "", column.column) for column in CONTENT_COLUMNS}
    assert len(GRAPH_BOX_ROWS) == len(set(GRAPH_BOX_ROWS)) == len(expected_graph)
    assert len(SIDECAR_BOX_ROWS) == len(set(SIDECAR_BOX_ROWS)) == len(expected_sidecar)
    assert set(GRAPH_BOX_ROWS) == expected_graph
    assert set(SIDECAR_BOX_ROWS) == expected_sidecar
    assert set(SIDECAR_PLANTERS) == {(table, column) for table, _disc, column in SIDECAR_BOX_ROWS}
    assert all(callable(planter) for planter in SIDECAR_PLANTERS.values())


def test_box_outcomes_is_complete_unique_and_every_gap_names_its_issue() -> None:
    outcomes = box_outcomes()
    expected_keys = {
        (store, holder, discriminator, prop, erase_kind, engine)
        for store, rows in (("graph", GRAPH_BOX_ROWS), ("sidecar", SIDECAR_BOX_ROWS))
        for holder, discriminator, prop in rows
        for erase_kind in ERASE_KINDS
        for engine in ENGINES
    }
    assert len(outcomes) == len(expected_keys)
    assert set(outcomes) == expected_keys
    for key, outcome in outcomes.items():
        assert isinstance(outcome, (Gone, Kept, Gap, NotApplicable, Undecided)), key
        if isinstance(outcome, Gap):
            assert re.fullmatch(r"#\d+", outcome.ref), key
            assert outcome.gap_variants, key
            assert not set(outcome.gap_variants) & set(outcome.kept_variants), key
        if isinstance(outcome, Kept):
            assert outcome.kept_variants, key
        text = outcome.reason if not isinstance(outcome, Undecided) else outcome.question
        assert isinstance(text, str) and len(text.strip()) > 10, key
        if not isinstance(outcome, Undecided):
            assert re.search(r"\.py:\d+", text), (key, text)


@pytest.mark.parametrize("repo_cls", [_RecordingRepo, _RecordingFalkorRepo])
def test_graph_planters_cover_every_non_na_row_and_markers_are_distinct(
    repo_cls: type[_RecordingRepo],
) -> None:
    outcomes = box_outcomes()
    engine = "falkor" if repo_cls is _RecordingFalkorRepo else "neo4j"
    ctx = _ctx()
    seen_markers: set[Any] = set()
    for erase_kind in ERASE_KINDS:
        repo = repo_cls()
        batch = plant_graph(repo, ctx, erase_kind)
        assert repo.calls, erase_kind
        planted_rows = {record.box_row for record in batch.records}
        for holder, discriminator, prop in GRAPH_BOX_ROWS:
            key = ("graph", holder, discriminator, prop, erase_kind, engine)
            outcome = outcomes[key]
            row = ("graph", holder, discriminator, prop)
            if isinstance(outcome, NotApplicable):
                assert row not in planted_rows, key
            else:
                assert row in planted_rows, key
        for record in batch.records:
            marker_key = _marker_key(record)
            assert marker_key not in seen_markers, record
            seen_markers.add(marker_key)
            uuid_value = str(record.uuid)
            if record.value_kind == "text":
                assert record.marker.isalnum(), record.marker
                assert not _UUID_RE.match(str(record.marker)), record.marker
                assert str(record.marker) != uuid_value
                assert str(record.marker) not in (ctx.memory_uuid, ctx.entity_uuid)
            else:
                assert record.marker != uuid_value

        # Plant an unrelated survivor set with other targets and the same namespace.
        survivor_ctx = _ctx(namespace=ctx.namespace, tag="surv")
        survivor_batch = plant_graph(repo, survivor_ctx, erase_kind)
        assert survivor_batch.records
        assert survivor_batch.survivor_uuids == tuple(
            dict.fromkeys(record.uuid for record in survivor_batch.records)
        )
        assert survivor_batch.survivor_keys == tuple(
            dict.fromkeys(record.box_row for record in survivor_batch.records)
        )
        for record in survivor_batch.records:
            marker_key = _marker_key(record)
            assert marker_key not in seen_markers, record
            seen_markers.add(marker_key)


def test_markers_in_json_properties_are_valid_json() -> None:
    repo = _RecordingRepo()
    ctx = _ctx()
    batch = plant_graph(repo, ctx, "memory")
    by_uuid_prop: dict[tuple[str, str], str] = {}
    for _query, params in repo.calls:
        props = params.get("props")
        if isinstance(props, dict) and isinstance(props.get("uuid"), str):
            for prop, value in props.items():
                if isinstance(value, str):
                    by_uuid_prop[(props["uuid"], prop)] = value
                elif isinstance(value, list) and all(isinstance(x, str) for x in value):
                    by_uuid_prop[(props["uuid"], prop)] = "\n".join(value)
    for record in batch.records:
        if record.property not in _JSON_PROPS or record.value_kind != "text":
            continue
        raw = by_uuid_prop.get((record.uuid, record.property))
        if raw is None:
            # A relationship property (e.g. value_json on a node is always in props).
            continue
        pieces = raw.split("\n")
        for piece in pieces:
            parsed = json.loads(piece)
            assert str(record.marker) in json.dumps(parsed), record
    # The properties actually present must embed their marker in valid JSON.
    assert any(
        record.property in _JSON_PROPS and record.value_kind == "text" for record in batch.records
    )


def test_absent_scenario_separation_and_prep_helpers() -> None:
    repo = _RecordingRepo()
    ctx = _ctx()
    main = plant_graph(repo, ctx, "absent", scenario="absent")
    assert main.records
    assert all(record.scenario == "absent" for record in main.records)
    assert all(record.holder != "TypedAssertion" for record in main.records)

    assertions_repo = _RecordingRepo()
    assertion_batch = plant_graph(
        assertions_repo, ctx, "absent", scenario="absent_assertions"
    )
    assert assertion_batch.records
    assert {record.holder for record in assertion_batch.records} == {"TypedAssertion"}
    assert all(record.scenario == "absent_assertions" for record in assertion_batch.records)

    twin_batch = plant_graph(_RecordingRepo(), ctx, "absent", scenario="absent_twin")
    assert {(record.holder, record.variant) for record in twin_batch.records} == {
        ("Episodic", "absent_twin"),
        ("TurnEvidence", "turn_via_twin"),
        ("TurnEvidence", "turn"),
    }
    assert all(record.scenario == "absent_twin" for record in twin_batch.records)
    assert all(record.holder != "Episodic" for record in main.records)
    remove_absent_target(repo, ctx)
    prep_repo = _RecordingRepo()
    prepare_namespace_after_loss(prep_repo, ctx)
    assert any("DETACH DELETE" in query for query, _params in repo.calls)
    assert any("MATCH (e:Entity" in query for query, _params in prep_repo.calls)


def _planted_record(
    *,
    marker: str,
    variant: str = "target",
    holder: str = "Entity",
    prop: str = "content",
) -> PlantRecord:
    return PlantRecord(
        holder=holder,
        discriminator="",
        property=prop,
        variant=variant,
        scenario="memory",
        marker=marker,
        value_kind="text",
        labels=(holder,),
        uuid=str(uuidlib.uuid4()),
        node_kind="node",
        store_kind="graph",
    )


def _graph_record(record: PlantRecord) -> GraphRecord:
    return GraphRecord(
        store="node",
        labels=record.labels,
        uuid=record.uuid,
        internal_id="1",
        properties={record.property: record.marker},
    )


def test_scan_reports_an_extra_leak_with_variant_and_place() -> None:
    record = _planted_record(marker="GRID00001")
    graph = [_graph_record(record)]
    result = compare_erase_scan(
        [record], graph, [], {record.box_row: Gone("deleted by cascade.py:1")}
    )
    assert not result.ok
    assert [leak.box for leak in result.leaks] == [record.box_row]
    assert result.leaks[0].variants == ("target",)
    message = "\n".join(result.failure_lines)
    assert "LEAK" in message and "target" in message and record.uuid in message
    assert "Entity.content" in message


def test_scan_reports_a_lost_kept_record() -> None:
    record = _planted_record(marker="GRID00002")
    result = compare_erase_scan(
        [record], [], [], {record.box_row: Kept("kept by unrelated.py:2", ("target",))}
    )
    assert not result.ok
    assert [item.box for item in result.lost] == [record.box_row]
    assert result.found_by_box == {}
    message = "\n".join(result.failure_lines)
    assert "LOST" in message and "target" in message and "Entity.content" in message


def _mixed_box() -> tuple[PlantRecord, PlantRecord, dict[Any, Gap]]:
    leaked = _planted_record(marker="GRID00011", variant="leaked")
    neighbour = _planted_record(marker="GRID00012", variant="neighbour")
    outcome = Gap("#895", "left by unrelated.py:2", ("leaked",), ("neighbour",))
    return leaked, neighbour, {leaked.box_row: outcome}


def test_scan_accepts_a_known_gap_beside_a_kept_record() -> None:
    leaked, neighbour, outcomes = _mixed_box()
    graph = [_graph_record(leaked), _graph_record(neighbour)]
    result = compare_erase_scan([leaked, neighbour], graph, [], outcomes)
    assert result.ok, result.failure_lines


def test_scan_reports_a_fixed_gap_that_is_still_registered() -> None:
    leaked, neighbour, outcomes = _mixed_box()
    result = compare_erase_scan([leaked, neighbour], [_graph_record(neighbour)], [], outcomes)
    assert not result.ok
    assert [item.variants for item in result.stale_gaps] == [("leaked",)]
    assert not result.lost and not result.leaks
    assert "STALE" in "\n".join(result.failure_lines)


def test_a_leaked_record_does_not_hide_a_lost_neighbour() -> None:
    leaked, neighbour, outcomes = _mixed_box()
    result = compare_erase_scan([leaked, neighbour], [_graph_record(leaked)], [], outcomes)
    assert not result.ok
    assert [item.variants for item in result.lost] == [("neighbour",)]
    assert not result.stale_gaps and not result.leaks


def test_a_kept_record_does_not_hide_a_leaked_neighbour() -> None:
    own = _planted_record(marker="GRID00013", variant="own")
    other = _planted_record(marker="GRID00014", variant="other")
    result = compare_erase_scan(
        [own, other],
        [_graph_record(own), _graph_record(other)],
        [],
        {own.box_row: Kept("kept by unrelated.py:2", ("own",))},
    )
    assert [item.variants for item in result.leaks] == [("other",)]


def test_one_kept_record_does_not_hide_a_lost_one_of_the_same_variant() -> None:
    first = _planted_record(marker="GRID00015")
    second = _planted_record(marker="GRID00016")
    result = compare_erase_scan(
        [first, second],
        [_graph_record(first)],
        [],
        {first.box_row: Kept("kept by unrelated.py:2", ("target",))},
    )
    assert [item.variants for item in result.lost] == [("target",)]


def test_a_copy_elsewhere_does_not_hide_a_kept_record_that_lost_its_text() -> None:
    record = _planted_record(marker="GRID00018")
    moved = _graph_record(record)._replace(uuid=str(uuidlib.uuid4()))
    outcomes = {record.box_row: Kept("kept by unrelated.py:2", ("target",))}
    result = compare_erase_scan([record], [moved], [], outcomes)
    assert [item.variants for item in result.lost] == [("target",)]
    assert [item.variants for item in result.copies] == [("target",)]


def test_scan_reports_a_new_copy_of_kept_text() -> None:
    record = _planted_record(marker="GRID00019")
    copy = _graph_record(record)._replace(properties={"summary": record.marker})
    outcomes = {record.box_row: Kept("kept by unrelated.py:2", ("target",))}
    result = compare_erase_scan([record], [_graph_record(record), copy], [], outcomes)
    assert not result.lost and not result.leaks
    assert len(result.copies) == 1 and result.copies[0].places[0].endswith(".summary")
    assert "COPY" in "\n".join(result.failure_lines)


def test_scan_reports_a_gap_that_one_of_its_records_no_longer_shows() -> None:
    first = _planted_record(marker="GRID00020", variant="leaked")
    second = _planted_record(marker="GRID00021", variant="leaked")
    outcomes = {first.box_row: Gap("#895", "left by unrelated.py:2", ("leaked",))}
    result = compare_erase_scan([first, second], [_graph_record(first)], [], outcomes)
    assert [item.variants for item in result.stale_gaps] == [("leaked",)]


def test_scan_reports_a_registered_variant_that_was_never_planted() -> None:
    record = _planted_record(marker="GRID00017")
    result = compare_erase_scan(
        [record],
        [_graph_record(record)],
        [],
        {record.box_row: Kept("kept by unrelated.py:2", ("target", "typo"))},
    )
    assert not result.ok
    assert [item.variants for item in result.unplanted] == [("typo",)]


def test_scan_names_the_variant_that_holds_a_box_marker() -> None:
    dead = _planted_record(marker="GRID00003", variant="dead")
    live = _planted_record(marker="GRID00004", variant="live")
    graph = [_graph_record(live)]
    result = compare_erase_scan(
        [dead, live], graph, [], {dead.box_row: Gone("deleted by cascade.py:3")}
    )
    assert not result.ok
    assert result.found_by_box == {dead.box_row: ("live",)}
    assert result.leaks[0].variants == ("live",)
    message = "\n".join(result.failure_lines)
    assert "live" in message and "dead" not in message


def test_lost_survivor_and_leftovers_share_one_failure_message() -> None:
    record = _planted_record(marker="GRID00005")
    scan = compare_erase_scan(
        [record],
        [_graph_record(record)],
        [],
        {record.box_row: Gone("deleted by cascade.py:5")},
    )
    before = {
        "nodes": {
            "survivor-node": {
                "labels": ["Entity"],
                "uuid": "survivor-node",
                "properties": {"uuid": "survivor-node", "content": "keep"},
            }
        },
        "relationships": {},
        "sqlite": {},
    }
    after = {"nodes": {}, "relationships": {}, "sqlite": {}}
    problems = [
        *scan.failure_lines,
        *survivor_problems(before, after, label="same-ns survivor"),
    ]
    message = combine_failure_report("grid failure", problems)
    assert "LEAK" in message
    assert "same-ns survivor: lost node survivor-node" in message
