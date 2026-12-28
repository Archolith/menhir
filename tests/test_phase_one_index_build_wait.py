"""Neo4j phase-one bootstrap waits for required indexes that are still building.

``CREATE INDEX`` returns while the index is POPULATING, so checking readiness straight after the
bootstrap refused to start on a healthy store.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from menhir.infrastructure import MemoryGraphAdapter
from menhir.infrastructure.neo4j_backend import schema_structure

OWN_INDEX = "entity_type_idx"
GRAPHITI_INDEX = "episode_content"
EPISODES = 5000
BATCH = 500


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class _BuildingRepo:
    """Answers index-progress reads from ``rows_at(now)``; accepts all other statements."""

    def __init__(self, clock: _Clock, rows_at: Callable[[float], list[dict[str, Any]]]) -> None:
        self.clock, self.rows_at = clock, rows_at

    def execute(self, query: str, params: dict[str, object] | None = None) -> list[dict[str, Any]]:
        return self.rows_at(self.clock.now) if query.startswith("SHOW INDEXES") else []


def _row(name: str, state: str, percent: float = 0.0) -> dict[str, Any]:
    return {"name": name, "state": state, "populationPercent": percent}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(schema_structure, "time", fake)
    return fake


def _bootstrap(clock: _Clock, rows_at: Callable[[float], list[dict[str, Any]]], **options: bool) -> Any:
    return MemoryGraphAdapter(neo4j=_BuildingRepo(clock, rows_at)).bootstrap_phase_one(**options)


@pytest.mark.unit
def test_waits_until_a_building_index_is_online(clock: _Clock) -> None:
    result = _bootstrap(clock, lambda now: [_row(OWN_INDEX, "ONLINE" if now >= 5 else "POPULATING")])

    assert result.success, result.failures
    assert clock.now >= 5


@pytest.mark.unit
def test_a_slow_build_that_advances_has_no_total_limit(clock: _Clock) -> None:
    def rows(now: float) -> list[dict[str, Any]]:
        return [_row(OWN_INDEX, "ONLINE" if now >= 600 else "POPULATING", now // 30)]

    result = _bootstrap(clock, rows)

    assert result.success, result.failures
    assert clock.now >= 600


@pytest.mark.unit
def test_progress_on_another_index_counts(clock: _Clock) -> None:
    def rows(now: float) -> list[dict[str, Any]]:
        if now >= 300:
            return [_row(OWN_INDEX, "ONLINE", 100.0)]
        return [_row(OWN_INDEX, "POPULATING"), _row("some_vector_index", "POPULATING", now // 30)]

    assert _bootstrap(clock, rows).success


@pytest.mark.unit
def test_a_stalled_build_is_reported_by_name(clock: _Clock) -> None:
    result = _bootstrap(clock, lambda _now: [_row(OWN_INDEX, "POPULATING", 42.0)])

    assert not result.success
    (failure,) = result.failures
    assert OWN_INDEX in failure and "42.0%" in failure
    assert clock.now < 2 * schema_structure._INDEX_BUILD_STALL_S


@pytest.mark.unit
@pytest.mark.parametrize("rows", [[], [_row(OWN_INDEX, "FAILED")]], ids=["absent", "failed"])
def test_absent_and_failed_indexes_are_not_waited_for(clock: _Clock, rows: list[dict[str, Any]]) -> None:
    _bootstrap(clock, lambda _now: rows)

    assert clock.now == 0


@pytest.mark.unit
@pytest.mark.parametrize("required", [True, False])
def test_graphiti_indexes_are_waited_for_only_when_required(clock: _Clock, required: bool) -> None:
    result = _bootstrap(
        clock,
        lambda now: [_row(GRAPHITI_INDEX, "ONLINE" if now >= 5 else "POPULATING")],
        require_graphiti=required,
    )

    assert result.success
    assert (clock.now >= 5) is required


@pytest.mark.online
def test_bootstrap_returns_with_a_slow_required_index_online(test_neo4j_repo: Any) -> None:
    """Real Neo4j: a full-text index still building when bootstrap starts is ONLINE when it returns."""
    adapter = MemoryGraphAdapter(neo4j=test_neo4j_repo)
    create = (
        "CREATE FULLTEXT INDEX episode_content IF NOT EXISTS"
        " FOR (e:Episodic) ON EACH [e.content, e.source, e.source_description, e.group_id]"
    )
    for name, prop in (("episode_uuid", "uuid"), ("episode_group_id", "group_id")):
        test_neo4j_repo.execute(f"CREATE INDEX {name} IF NOT EXISTS FOR (n:Episodic) ON (n.{prop})")
    adapter.bootstrap_phase_one(schema_only=True)  # so only the full-text index is left to build
    test_neo4j_repo.execute("DROP INDEX episode_content IF EXISTS")
    try:
        # Small batches with the full-text index dropped: one large write exhausts CI's 384 MB heap.
        for first in range(0, EPISODES, BATCH):
            test_neo4j_repo.execute(
                "UNWIND range($first, $last) AS i CREATE (e:Episodic {uuid: 'wait-' + i, group_id: 'wait',"
                " content: reduce(s = '', w IN range(1, 150) | s + ' word' + (i * w % 50000))})",
                {"first": first, "last": first + BATCH - 1},
            )
        test_neo4j_repo.execute(create)
        assert adapter.phase_one_schema_ready(schema_only=True) is False, "index built too fast to test the wait"

        result = adapter.bootstrap_phase_one(require_graphiti=True, schema_only=True)

        assert result.success, result.failures
        assert adapter.phase_one_schema_ready(schema_only=True) is True
    finally:
        test_neo4j_repo.execute("DROP INDEX episode_content IF EXISTS")
        for _ in range(0, EPISODES, BATCH):
            test_neo4j_repo.execute(
                "MATCH (e:Episodic {group_id: 'wait'}) WITH e LIMIT $batch DETACH DELETE e", {"batch": BATCH}
            )
        test_neo4j_repo.execute(create)
