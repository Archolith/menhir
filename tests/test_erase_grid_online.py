"""Online erasure grid (#895 unit 4): one scenario per erase kind and engine.

Neo4j runs through ``test_neo4j_repo``; FalkorDBLite through a per-test
``FalkorLiteRepository`` with the installed indexes built.  Each scenario plants every
compatible holder, the real sidecar rows, and unrelated survivor sets, then erases
through ``ErasureCoordinator`` and searches the whole graph and every sidecar table.
"""

from __future__ import annotations

import uuid as uuidlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from menhir.core.bootstrap import _clear_old_repair_receipts
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import ErasureCoordinator
from tests._erase_grid import (
    BoxRow,
    ENGINES,
    Gap,
    GridCtx,
    Kept,
    Outcome,
    PlantBatch,
    PlantRecord,
    box_outcomes,
    combine_failure_report,
    compare_erase_scan,
    marker_value_matches,
    plant_graph,
    plant_sidecar,
    planted_location_problem,
    planted_marker_hits,
    prepare_namespace_after_loss,
    remove_absent_target,
    snapshot_contains_planted,
    survivor_problems,
    survivor_snapshot_keys,
)
from tests._erasure_canary import GraphRecord, graph_records, snapshot, sqlite_records
from tests._falkor_indexes import build_installed_indexes

_SCENARIOS = (
    pytest.param("memory", "memory", id="memory"),
    pytest.param("entity", "entity", id="entity"),
    pytest.param("absent", "absent", id="absent"),
    pytest.param("absent", "absent_assertions", id="absent_assertions"),
    pytest.param("absent", "absent_twin", id="absent_twin"),
    pytest.param("namespace", "namespace", id="namespace"),
    pytest.param("namespace_after_loss", "namespace_after_loss", id="namespace_after_loss"),
)


class _Rig:
    def __init__(self, repo: Any, tmp_path: Path, engine: str) -> None:
        self.repo = repo
        self.engine = engine
        self.db_path = tmp_path / "grid_sidecar.db"
        McpTelemetryStore(db_path=self.db_path)._ensure_ready()
        self.journal = GraphOperationsJournal(db_path=self.db_path)
        self.subjects = ErasureSubjectStore(db_path=self.db_path)
        self.adapter = MemoryGraphAdapter(neo4j=repo)
        self.coord = ErasureCoordinator(
            graph_adapter=self.adapter,
            journal=self.journal,
            subjects=self.subjects,
        )


@pytest.fixture(params=ENGINES)
def rig(request, tmp_path):
    if request.param == "neo4j":
        yield _Rig(request.getfixturevalue("test_neo4j_repo"), tmp_path, "neo4j")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "grid.rdb", database="menhir_grid_test")
    try:
        build_installed_indexes(repo)
        yield _Rig(repo, tmp_path, "falkor")
    finally:
        repo.close(force=True)


def _ctx(namespace: str) -> GridCtx:
    return GridCtx(
        namespace=namespace,
        memory_uuid=str(uuidlib.uuid4()),
        entity_uuid=str(uuidlib.uuid4()),
        other_namespace=f"{namespace}-other",
        tag="",
    )


@dataclass(frozen=True)
class _Survivor:
    label: str
    keys: tuple[str, ...]
    before: dict[str, Any]


def _box_text(box: BoxRow) -> str:
    store, holder, discriminator, prop = box
    name = f"{holder}[{discriminator}]" if discriminator else holder
    return f"{store} {name}.{prop}"


def _found_text(found: dict[BoxRow, tuple[str, ...]]) -> str:
    if not found:
        return "none"
    return "; ".join(
        f"{_box_text(box)} via {'/'.join(variants)}"
        for box, variants in sorted(found.items(), key=lambda item: _box_text(item[0]))
    )


def _erase_once(rig: _Rig, erase_kind: str, ctx: GridCtx) -> dict[str, Any]:
    if erase_kind in ("namespace", "namespace_after_loss"):
        return rig.coord.erase_namespace(ctx.namespace)
    if erase_kind == "entity":
        return rig.coord.erase_memory(ctx.entity_uuid)
    return rig.coord.erase_memory(ctx.memory_uuid)


#: What the first erase of each scenario reports; the repeat always finds nothing left in the graph.
#: Single-key erases leave the namespace-keyed recall query log unchecked, so they report
#: ``erased_incomplete``; a namespace erase clears that row and stays ``erased``.
_FIRST_REASON = {
    "memory": "erased_incomplete",
    "entity": "erased_incomplete",
    "absent": "erased_incomplete",
    "absent_assertions": "erased_incomplete",
    "absent_twin": "erased_incomplete",
    "namespace": "erased",
    "namespace_after_loss": "erased",
}


def _reply_problems(
    label: str,
    reply: dict[str, Any],
    reason: str,
    outcomes: dict[BoxRow, Outcome],
    *,
    may_report_more: bool = False,
) -> list[str]:
    """The reply must state the result and name every sidecar column whose text it left."""
    problems: list[str] = []
    if reply.get("reason") != reason:
        problems.append(
            f"{label} erase reported {reply.get('reason')!r} "
            f"{reply.get('incomplete_reasons') or ''}, expected {reason!r}"
        )
    if reason == "erased_incomplete" and reply.get("incomplete_reasons") != [
        "saved_queries_unchecked"
    ]:
        problems.append(
            f"{label} erase reported incomplete_reasons="
            f"{reply.get('incomplete_reasons')!r}, expected ['saved_queries_unchecked']"
        )
    left = sorted(
        f"{box[1]}.{box[3]}"
        for box, outcome in outcomes.items()
        if box[0] == "sidecar" and isinstance(outcome, (Kept, Gap))
    )
    reported = set(reply.get("not_covered") or ())
    if not (reported >= set(left) if may_report_more else reported == set(left)):
        problems.append(
            f"{label} erase reported not_covered={sorted(reply.get('not_covered') or ())}, "
            f"but the sidecar columns it leaves are {left}"
        )
    return problems


def _unmarked_nodes(rig: _Rig, uuids: tuple[str, ...]) -> dict[str, Any]:
    """The complete unmarked nodes only: an erase may rightly change the edges around them."""
    nodes = snapshot(rig.repo, None, uuids)["nodes"] if uuids else {}
    return {
        "nodes": {key: node for key, node in nodes.items() if node["uuid"] in uuids},
        "relationships": {},
        "sqlite": {},
    }


def _plant_main_sidecar(rig: _Rig, erase_kind: str, ctx: GridCtx) -> PlantBatch:
    return plant_sidecar(rig.db_path, ctx, erase_kind)


def _survivor_contexts(erase_kind: str, ctx: GridCtx) -> list[tuple[str, GridCtx]]:
    specs: list[tuple[str, GridCtx]] = []
    if erase_kind in ("memory", "entity", "absent"):
        specs.append(
            (
                "same-ns survivor",
                GridCtx(
                    namespace=ctx.namespace,
                    memory_uuid=str(uuidlib.uuid4()),
                    entity_uuid=str(uuidlib.uuid4()),
                    other_namespace=f"{ctx.namespace}-surv-other",
                    tag="",
                ),
            )
        )
    specs.append(
        (
            "other-ns survivor",
            GridCtx(
                namespace=ctx.other,
                memory_uuid=str(uuidlib.uuid4()),
                entity_uuid=str(uuidlib.uuid4()),
                other_namespace=f"{ctx.other}-other",
                tag="",
            ),
        )
    )
    return specs


def _plant_survivors(
    rig: _Rig, erase_kind: str, context_specs: list[tuple[str, GridCtx]]
) -> list[tuple[str, tuple[PlantRecord, ...], tuple[str, ...]]]:
    planted: list[tuple[str, tuple[PlantRecord, ...], tuple[str, ...]]] = []
    for label, sctx in context_specs:
        graph = plant_graph(rig.repo, sctx, erase_kind)
        sidecar = _plant_main_sidecar(rig, erase_kind, sctx)
        planted.append(
            (label, tuple([*graph.records, *sidecar.records]), graph.unmarked_uuids)
        )
    return planted


def _prep_problems(
    batch: PlantBatch,
    graph: list[GraphRecord],
    ctx: GridCtx,
    survivor: str | None,
) -> list[str]:
    if not survivor:
        return ["namespace_after_loss preparation found no target Entity to absorb"]
    problems: list[str] = []
    if any(
        record.store == "node" and record.uuid in (ctx.memory_uuid, ctx.entity_uuid)
        for record in graph
    ):
        problems.append("preparation left the target Episodic/Entity in the graph")
    survivor_node = next(
        (record for record in graph if record.store == "node" and record.uuid == survivor),
        None,
    )
    if survivor_node is None:
        return [*problems, f"preparation did not create survivor Entity {survivor}"]
    props = survivor_node.properties
    for record in batch.records:
        if record.uuid == ctx.memory_uuid or (
            record.holder == "MENTIONS" and record.variant == "target"
        ):
            if planted_marker_hits(graph, (), record.marker, record.value_kind):
                problems.append(
                    "preparation left marker for "
                    f"{_box_text(record.box_row)} variant {record.variant}"
                )
            continue
        if record.uuid != ctx.entity_uuid:
            problem = planted_location_problem(graph, (), record)
            if problem:
                problems.append("after preparation: " + problem)
            continue
        if record.property in {"merge_audit", "content_embedding"}:
            if planted_marker_hits(graph, (), record.marker, record.value_kind):
                problems.append(
                    f"preparation did not drop absorbed Entity {record.property} marker"
                )
            continue
        value = props.get(record.property)
        if value is None or not marker_value_matches(
            record.value_kind, value, record.marker
        ):
            problems.append(
                f"preparation did not carry absorbed Entity {record.property} to survivor"
            )
        if record.property in {"summary", "content"}:
            history = props.get("merge_audit")
            held = isinstance(history, list) and any(
                isinstance(entry, str) and str(record.marker) in entry
                for entry in history
            )
            if not held:
                problems.append(
                    "preparation history lost absorbed "
                    f"{record.property} marker on survivor {survivor}"
                )
    held_boxes = {
        record.box_row
        for record in batch.records
        if planted_marker_hits(graph, (), record.marker, record.value_kind)
    }
    problems.extend(
        f"nothing left to erase for {_box_text(box)} after preparation"
        for box in sorted({record.box_row for record in batch.records} - held_boxes)
    )
    return problems


def _before_survivors(
    rig: _Rig,
    planted: list[tuple[str, tuple[PlantRecord, ...], tuple[str, ...]]],
    side_rows: list[dict[str, Any]],
) -> tuple[list[_Survivor], list[str]]:
    survivors: list[_Survivor] = []
    problems: list[str] = []
    for label, records, unmarked in planted:
        keys = (*survivor_snapshot_keys(records, side_rows), *unmarked)
        before = snapshot(rig.repo, rig.db_path, keys)
        held = {node["uuid"] for node in before["nodes"].values()}
        problems.extend(
            f"{label} snapshot missing unmarked node {uuid}"
            for uuid in unmarked
            if uuid not in held
        )
        for record in records:
            if not snapshot_contains_planted(before, record):
                problems.append(
                    f"{label} snapshot missing planted {_box_text(record.box_row)} "
                    f"variant {record.variant} uuid {record.uuid}"
                )
        survivors.append(_Survivor(label, keys, before))
    return survivors, problems


def _outcome_map(
    records: list[PlantRecord], erase_kind: str, engine: str
) -> dict[BoxRow, Outcome]:
    registered = box_outcomes()
    return {
        record.box_row: registered[
            (
                record.box_row[0],
                record.box_row[1],
                record.box_row[2],
                record.box_row[3],
                erase_kind,
                engine,
            )
        ]
        for record in records
    }


# Planning the memory-delete statement for the first time costs over 20 s of CPU, and CI shares its
# CPUs between three databases and the test workers, so the usual 60 s is not enough.
@pytest.mark.timeout(240)
@pytest.mark.online
@pytest.mark.parametrize("erase_kind,scenario", _SCENARIOS)
def test_erase_grid_scenario(rig: _Rig, erase_kind: str, scenario: str) -> None:
    namespace = f"grid-{uuidlib.uuid4().hex[:8]}"
    ctx = _ctx(namespace)
    problems: list[str] = []

    graph_batch = plant_graph(rig.repo, ctx, erase_kind, scenario=scenario)
    if erase_kind == "absent":
        remove_absent_target(rig.repo, ctx)

    graph_pre: list[GraphRecord] | None = None
    if erase_kind == "namespace_after_loss":
        initial_graph = graph_records(rig.repo)
        for record in graph_batch.records:
            problem = planted_location_problem(initial_graph, (), record)
            if problem:
                problems.append("pre-scan before preparation: " + problem)
        survivor_uuid = prepare_namespace_after_loss(rig.repo, ctx, graph_batch)
        graph_pre = graph_records(rig.repo)
        problems.extend(_prep_problems(graph_batch, graph_pre, ctx, survivor_uuid))
        sidecar_ctx = GridCtx(
            namespace=ctx.namespace,
            memory_uuid=survivor_uuid or ctx.memory_uuid,
            entity_uuid=ctx.entity_uuid,
            other_namespace=ctx.other,
            tag=ctx.tag,
        )
        sidecar_batch = _plant_main_sidecar(rig, erase_kind, sidecar_ctx)
    else:
        sidecar_batch = _plant_main_sidecar(rig, erase_kind, ctx)

    main_records = [*graph_batch.records, *sidecar_batch.records]
    survivor_planted = _plant_survivors(
        rig, erase_kind, _survivor_contexts(erase_kind, ctx)
    )
    side_pre = sqlite_records(rig.db_path)
    if graph_pre is None:
        graph_pre = graph_records(rig.repo)
        for record in main_records:
            problem = planted_location_problem(graph_pre, side_pre, record)
            if problem:
                problems.append("pre-scan: " + problem)
    else:
        for record in sidecar_batch.records:
            problem = planted_location_problem(graph_pre, side_pre, record)
            if problem:
                problems.append("pre-scan sidecar: " + problem)

    if scenario in ("absent", "absent_twin"):
        keys = rig.adapter.erase_target_namespace_keys(ctx.memory_uuid)
        if keys != []:
            problems.append(
                "absent setup: erase_target_namespace_keys resolved "
                f"{keys!r}; the absent branch would not be used"
            )
        leftover = rig.adapter.episodic_twin_uuids(ctx.memory_uuid)
        if bool(leftover) != (scenario == "absent_twin"):
            problems.append(f"{scenario} setup: leftover queue nodes resolved: {leftover!r}")
    elif scenario == "absent_assertions":
        keys = rig.adapter.erase_target_namespace_keys(ctx.memory_uuid)
        if not keys:
            problems.append(
                "absent assertion setup resolved no namespace key; the full cascade "
                "is not being exercised"
            )

    survivors, survivor_setup = _before_survivors(rig, survivor_planted, side_pre)
    problems.extend(survivor_setup)
    outcomes = _outcome_map(main_records, erase_kind, rig.engine)
    # A namespace erase deletes these with the namespace; every other erase must not touch them.
    unmarked = (
        ()
        if erase_kind in ("namespace", "namespace_after_loss")
        else tuple(uuid for uuid in graph_batch.unmarked_uuids if uuid != ctx.memory_uuid)
    )
    unmarked_before = _unmarked_nodes(rig, unmarked)
    if len(unmarked_before["nodes"]) != len(unmarked):
        problems.append(f"setup: unmarked nodes {unmarked} are not all in the graph")

    first = _erase_once(rig, erase_kind, ctx)
    problems.extend(_reply_problems("first", first, _FIRST_REASON[scenario], outcomes))
    graph_after = graph_records(rig.repo)
    side_after = sqlite_records(rig.db_path)
    scan = compare_erase_scan(main_records, graph_after, side_after, outcomes)
    after_first: dict[str, dict[str, Any]] = {}
    for entry in survivors:
        after = snapshot(rig.repo, rig.db_path, entry.keys)
        after_first[entry.label] = after
        problems.extend(survivor_problems(entry.before, after, label=entry.label))

    second = _erase_once(rig, erase_kind, ctx)
    # A repeated namespace erase finds no members, so it cannot check the uuid-keyed columns and
    # also reports the ones that hold other records' rows. A repeated single-key erase still
    # matches the already-blank sidecar rows and the saved query row survives, so it reports the
    # saved-query gap instead.
    problems.extend(
        _reply_problems(
            "repeat",
            second,
            (
                "graph_already_absent"
                if erase_kind in ("namespace", "namespace_after_loss")
                else "erased_incomplete"
            ),
            outcomes,
            may_report_more=erase_kind in ("namespace", "namespace_after_loss"),
        )
    )
    problems.extend(
        survivor_problems(
            unmarked_before, _unmarked_nodes(rig, unmarked), label="unmarked neighbour"
        )
    )
    graph_second = graph_records(rig.repo)
    side_second = sqlite_records(rig.db_path)
    scan2 = compare_erase_scan(main_records, graph_second, side_second, outcomes)
    for entry in survivors:
        after = snapshot(rig.repo, rig.db_path, entry.keys)
        problems.extend(
            survivor_problems(
                after_first[entry.label],
                after,
                label=f"{entry.label} after repeat erase",
            )
        )
    if scan.found_by_box != scan2.found_by_box:
        problems.append(
            "repeat erase changed the found set: first "
            f"[{_found_text(dict(scan.found_by_box))}]; second "
            f"[{_found_text(dict(scan2.found_by_box))}]"
        )
    # The next start clears the old receipts an erase leaves.
    _clear_old_repair_receipts(rig.adapter.backend)
    graph_started = graph_records(rig.repo)
    problems.extend(
        f"still present after a start: {_box_text(record.box_row)}"
        for record in main_records
        if record.holder == "ViewProjectionRepair"
        and planted_marker_hits(graph_started, (), record.marker, record.value_kind)
    )
    scan_failures = list(scan.failure_lines)
    if not scan2.ok and scan2.found_by_box != scan.found_by_box:
        scan_failures.extend(
            line for line in scan2.failure_lines if line not in scan_failures
        )
    failure_lines = [*problems, *scan_failures]
    title = (
        f"erase grid {erase_kind}/{scenario} on {rig.engine} "
        f"(first={first.get('reason')!r}, repeat={second.get('reason')!r})"
    )
    assert not failure_lines, combine_failure_report(
        title, [*failure_lines, *scan.undecided_lines]
    )
    print("\n".join([title, *scan.report_lines]))
