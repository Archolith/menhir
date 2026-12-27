"""Offline check A for the erasure grid (#895): every box is accounted for."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from menhir.infrastructure.graph_text_inventory import (
    GRAPH_TEXT_INVENTORY,
    EraseAction,
    HolderSelector,
    TextHolder,
)
from menhir.infrastructure.telemetry.erasure_inventory import (
    CONTENT_COLUMNS,
    ContentColumn,
    ErasureShape,
)
from tests._erase_grid import (
    ENGINES,
    ERASE_KINDS,
    BoxKey,
    Gap,
    Gone,
    GridCtx,
    Kept,
    Undecided,
    box_outcomes,
    plant_graph,
    plant_sidecar,
)
from tests._sidecar_fixture import build_sidecar

pytestmark = [pytest.mark.unit]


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
        memory_uuid="00000000-0000-4000-8000-000000000001",
        entity_uuid="00000000-0000-4000-8000-000000000002",
        other_namespace=f"{namespace}-other",
        tag=tag,
    )


def _expected_keys(
    graph_inventory: Sequence[TextHolder],
    sidecar_inventory: Sequence[ContentColumn],
) -> list[BoxKey]:
    rows = [
        ("graph", holder.name, holder.discriminator, prop)
        for holder in graph_inventory
        for prop in holder.text_properties
    ]
    rows.extend(
        ("sidecar", entry.table, "", entry.column) for entry in sidecar_inventory
    )
    keys = [
        (store, holder, discriminator, prop, erase_kind, engine)
        for store, holder, discriminator, prop in rows
        for erase_kind in ERASE_KINDS
        for engine in ENGINES
    ]
    duplicates = sorted({key for key in keys if keys.count(key) > 1})
    assert not duplicates, f"expected coverage keys contain duplicates: {duplicates}"
    return keys


def _coverage_problems(
    graph_inventory: Sequence[TextHolder],
    sidecar_inventory: Sequence[ContentColumn],
) -> list[str]:
    """Every registry box accounted for, with a real reason or question."""
    expected = set(_expected_keys(graph_inventory, sidecar_inventory))
    outcomes = box_outcomes()
    actual = set(outcomes)
    problems = [f"missing box: {key!r}" for key in sorted(expected - actual)]
    problems.extend(f"stale box: {key!r}" for key in sorted(actual - expected))
    for key, outcome in sorted(outcomes.items()):
        if isinstance(outcome, Undecided):
            if not outcome.question.strip():
                problems.append(f"empty question for box {key!r}")
            continue
        if not outcome.reason.strip():
            problems.append(f"empty reason for box {key!r}")
        if isinstance(outcome, Gap) and not outcome.ref.strip():
            problems.append(f"GAP box with empty ref: {key!r}")
    return problems


def test_every_box_is_accounted_for() -> None:
    problems = _coverage_problems(GRAPH_TEXT_INVENTORY, CONTENT_COLUMNS)
    assert not problems, "coverage problems:\n" + "\n".join(problems)


def test_every_gone_kept_or_gap_box_has_a_planter(tmp_path) -> None:
    planted: set[BoxKey] = set()
    for engine, repo_cls in (("neo4j", _RecordingRepo), ("falkor", _RecordingFalkorRepo)):
        for erase_kind in ERASE_KINDS:
            repo = repo_cls()
            batch = plant_graph(repo, _ctx(tag=f"{engine}{erase_kind}"), erase_kind)
            for record in batch.records:
                planted.add(
                    (
                        record.store,
                        record.holder,
                        record.discriminator,
                        record.property,
                        erase_kind,
                        engine,
                    )
                )
    build_sidecar(tmp_path).close()
    db_path = tmp_path / "t.db"
    for erase_kind in ERASE_KINDS:
        batch = plant_sidecar(db_path, _ctx(tag=erase_kind), erase_kind)
        for record in batch.records:
            for engine in ENGINES:
                planted.add(
                    (
                        record.store,
                        record.holder,
                        record.discriminator,
                        record.property,
                        erase_kind,
                        engine,
                    )
                )
    missing = [
        key
        for key, outcome in sorted(box_outcomes().items())
        if isinstance(outcome, (Gone, Kept, Gap)) and key not in planted
    ]
    assert not missing, f"GONE/KEPT/GAP boxes with no planter: {missing}"


def test_no_box_is_undecided() -> None:
    grouped: dict[tuple[str, str, str, str, str], set[str]] = {}
    for (store, holder, discriminator, prop, erase_kind, _engine), outcome in box_outcomes().items():
        if isinstance(outcome, Undecided):
            grouped.setdefault(
                (store, holder, discriminator, prop, outcome.question), set()
            ).add(erase_kind)
    lines = []
    for (store, holder, discriminator, prop, question), kinds in sorted(grouped.items()):
        ordered = [kind for kind in ERASE_KINDS if kind in kinds]
        lines.append(
            f"{store} {holder}[{discriminator}].{prop}: "
            f"kinds: {', '.join(ordered)}: {question}"
        )
    assert not lines, "UNDECIDED boxes:\n" + "\n".join(lines)


def test_fake_extra_graph_holder_fails_coverage() -> None:
    extra = TextHolder(
        name="FakeExtraHolder",
        kind="node",
        text_properties=("fake_extra_prop",),
        selectors=(HolderSelector.CLOSURE,),
        action=EraseAction.DELETE,
    )
    problems = _coverage_problems((*GRAPH_TEXT_INVENTORY, extra), CONTENT_COLUMNS)
    assert any("FakeExtraHolder" in problem and "fake_extra_prop" in problem for problem in problems), problems


def test_fake_extra_sidecar_column_fails_coverage() -> None:
    extra = ContentColumn(
        table="fake_extra_table",
        column="fake_extra_column",
        shape=ErasureShape.ANY_SUBJECT,
        key_columns=("node_uuid",),
    )
    problems = _coverage_problems(GRAPH_TEXT_INVENTORY, (*CONTENT_COLUMNS, extra))
    assert any(
        "fake_extra_table" in problem and "fake_extra_column" in problem
        for problem in problems
    ), problems
