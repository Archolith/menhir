"""#469: the fulltext ranking hook through the real 1.0.1 keyword search path.

The whole path is exercised: the public ``graphiti_core.search.search_utils.node_fulltext_search``
and ``edge_fulltext_search`` primitives route through the driver's ``search_ops``, which is a real
``MenhirSearchOperations``; the lane itself is Menhir's three-step keyword search or, in a replay,
one by-uuid load in the served order. No database and no network: the driver is a scripted fake.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

import pytest
from graphiti_core.driver.driver import GraphProvider
from graphiti_core.search import search_utils
from graphiti_core.search.search_filters import SearchFilters

from menhir.domain.graphiti_observation import GraphitiObservation
from menhir.domain.keyword_ranking import FieldStatistics, LaneStatistics
from menhir.infrastructure.graphiti_candidate_capture import (
    CandidateCapture,
    capture_candidates,
    fulltext_ranking_key_sha256,
)
from menhir.infrastructure.graphiti_fulltext_ranking import (
    active_fulltext_ranking,
    fulltext_ranking,
    fulltext_ranking_key,
    load_entities_by_uuid,
    load_facts_by_uuid,
)
from menhir.infrastructure.graphiti_observation_store import build_observation
from menhir.infrastructure.graphiti_replay_serving import (
    ReplayContext,
    ReplayDiverged,
    bound_replay_context,
)
from menhir.infrastructure.graphiti_request_log import GraphitiRequestLog
from menhir.infrastructure.graphiti_vector_search import MenhirSearchOperations
from menhir.infrastructure.search_step_records import (
    SearchStepRecord,
    search_step_sink,
    set_search_step_sink,
)

_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
_QUERY = "alpha beta"
_LIMIT = 5
_GROUPS = ["g"]

#: The lane's search step record, as ``graphiti_keyword_search`` names it.
_STEP_LANE = {"node": "keyword_entity", "edge": "keyword_fact"}

#: total 3, mean lengths (7, 60): the Menhir keyword ranking orders c, b, a on BM25.
_RANKED_CANDIDATES = [
    {"uuid": "a", "f1": "alpha", "f2": ""},
    {"uuid": "b", "f1": "alpha beta", "f2": ""},
    {"uuid": "c", "f1": "", "f2": "alpha alpha beta beta"},
]


class _Rec(dict):
    def data(self) -> dict[str, Any]:
        return dict(self)


def _entity_row(uuid: str, *, name: str | None = None, group_id: str = "g") -> dict[str, Any]:
    return {
        "uuid": uuid,
        "name": uuid if name is None else name,
        "group_id": group_id,
        "created_at": _NOW,
        "summary": "",
        "labels": ["Entity"],
        "attributes": {"uuid": uuid, "extra": 1},
    }


def _fact_row(uuid: str, *, fact: str | None = None, group_id: str = "g") -> dict[str, Any]:
    return {
        "uuid": uuid,
        "source_node_uuid": "s",
        "target_node_uuid": "t",
        "group_id": group_id,
        "created_at": _NOW,
        "name": "knows",
        "fact": uuid if fact is None else fact,
        "episodes": ["ep"],
        "expired_at": None,
        "valid_at": None,
        "invalid_at": None,
        "reference_time": None,
        "attributes": {"uuid": uuid},
    }


def _row(lane: str, uuid: str, *, group_id: str = "g") -> dict[str, Any]:
    if lane == "node":
        return _entity_row(uuid, group_id=group_id)
    return _fact_row(uuid, group_id=group_id)


class _EmptyStatistics:
    """Whole-database statistics that know nothing: ranking falls back to the live counts."""

    async def get(self, _driver: Any, _lane: Any) -> LaneStatistics:
        empty = FieldStatistics(documents=0, mean_length=0.0, frequencies={})
        return LaneStatistics(fields=(empty, empty))


class _LaneDriver:
    """A fake Neo4j driver carrying a real ``MenhirSearchOperations`` as its search interface.

    The Menhir keyword lane's three statements (count, candidates, rows) come from a script. The
    by-uuid load answers in uuid order and applies the ``uuids`` parameter and, when the statement
    carries one, the ``group_ids`` filter to the rows it holds: so the read order differs from a
    served order, and a row outside the searched groups is not found.
    """

    provider = GraphProvider.NEO4J

    def __init__(
        self,
        *,
        candidates: Sequence[dict[str, Any]] = (),
        rows: Sequence[dict[str, Any]] = (),
        by_uuid_rows: Sequence[dict[str, Any]] | None = None,
        total: int = 3,
    ) -> None:
        self._search_ops: MenhirSearchOperations | None = None
        self.candidates = list(candidates)
        self.rows = list(rows)
        self.by_uuid_rows = list(rows) if by_uuid_rows is None else list(by_uuid_rows)
        self.total = total
        self.calls: list[tuple[str, dict[str, Any]]] = []

    @property
    def search_ops(self) -> MenhirSearchOperations:
        """One real operations instance per driver, as the real drivers install."""
        ops = self._search_ops
        if ops is None:
            ops = self._search_ops = MenhirSearchOperations()
            # The whole-database statistics read their own statements; these tests script the
            # search's three, so the statistics are a fixed, empty set (live counts apply).
            ops._keyword_statistics = _EmptyStatistics()  # type: ignore[assignment]
        return ops

    async def execute_query(self, query: str, **kwargs: Any) -> tuple[list[Any], None, None]:
        self.calls.append((query, kwargs))
        if "AS total" in query:
            return [_Rec({"total": self.total})], None, None
        if "$needles" in query:
            return [_Rec(row) for row in self.candidates], None, None
        if "$ranked_uuids" in query:
            return [_Rec(row) for row in self.rows], None, None
        if "uuid IN $uuids" in query:
            return [_Rec(row) for row in self._load(query, kwargs)], None, None
        raise AssertionError(f"unexpected statement: {query}")

    def _load(self, query: str, kwargs: Mapping[str, Any]) -> list[dict[str, Any]]:
        wanted = set(kwargs["uuids"])
        rows = [row for row in self.by_uuid_rows if row["uuid"] in wanted]
        if "group_id IN $tenant_namespaces" in query:
            groups = kwargs["tenant_namespaces"]
            rows = [row for row in rows if row["group_id"] in groups]
        return sorted(rows, key=lambda row: row["uuid"])


def _live_driver(lane: str) -> _LaneDriver:
    """A driver scripted for one live Menhir keyword lane over a, b, c, ranked c, b, a."""
    return _LaneDriver(
        total=3,
        candidates=_RANKED_CANDIDATES,
        rows=[_row(lane, uuid) for uuid in ("a", "b", "c")],
    )


def _graph(
    lane: str,
    *,
    uuids: Sequence[str] = ("a", "b", "c"),
    groups: Mapping[str, str] | None = None,
) -> _LaneDriver:
    """A driver whose by-uuid load holds these rows, each in its group (``g`` by default)."""
    of = groups or {}
    return _LaneDriver(by_uuid_rows=[_row(lane, uuid, group_id=of.get(uuid, "g")) for uuid in uuids])


async def _search(lane: str, driver: _LaneDriver, group_ids: list[str] | None) -> list[Any]:
    """The REAL 1.0.1 public primitive of ``lane``, which routes through ``driver.search_ops``."""
    primitive = getattr(search_utils, f"{lane}_fulltext_search")
    return await primitive(driver, _QUERY, SearchFilters(), group_ids, _LIMIT)


def _key(lane: str, group_ids: list[str] | None) -> dict[str, Any]:
    return fulltext_ranking_key(lane, _QUERY, SearchFilters(), group_ids, _LIMIT)


def _key_sha256(lane: str, group_ids: list[str] | None) -> str:
    return fulltext_ranking_key_sha256(_key(lane, group_ids))


def _assert_by_uuid_load(lane: str, query: str) -> None:
    if lane == "node":
        assert "n.uuid IN $uuids" in query
    else:
        assert "e.uuid IN $uuids" in query and "startNode(e)" in query


@contextmanager
def _search_steps(sink: Callable[[Any], None] | None = None) -> Iterator[list[Any]]:
    """Installs a search step sink for the block, restoring the previous one after."""
    steps: list[Any] = []
    previous = search_step_sink()

    def record(step: Any) -> None:
        steps.append(step)
        if sink is not None:
            sink(step)

    set_search_step_sink(record)
    try:
        yield steps
    finally:
        set_search_step_sink(previous)


def _observation(capture: CandidateCapture) -> GraphitiObservation:
    observation, _vectors, _subjects = build_observation(
        GraphitiRequestLog(), capture, namespace="g", source_episode_uuid="ep1", capture_id="c1"
    )
    return observation


def _replay(lane: str, group_ids: list[str] | None, served: Sequence[str]) -> ReplayContext:
    """A verify-mode replay holding one recorded ranking for ``lane``'s key."""
    capture = CandidateCapture()
    capture.record_ranking(_key_sha256(lane, group_ids), list(served))
    return ReplayContext.from_observation(_observation(capture), {}, mode="verify")


class _RecordingHook:
    """A ``FulltextRanking`` that serves what it is given and keeps every call it receives."""

    def __init__(self, served: Sequence[str] | None = None) -> None:
        self.served = None if served is None else list(served)
        self.ranking_calls: list[tuple[str, dict[str, Any]]] = []
        self.observed_calls: list[tuple[str, dict[str, Any], list[str]]] = []
        self.unavailable_calls: list[tuple[str, dict[str, Any], list[str]]] = []

    def ranking(self, lane: str, key: Mapping[str, Any]) -> Sequence[str] | None:
        self.ranking_calls.append((lane, dict(key)))
        return None if self.served is None else list(self.served)

    def observed(self, lane: str, key: Mapping[str, Any], uuids: Sequence[str]) -> None:
        self.observed_calls.append((lane, dict(key), list(uuids)))

    def unavailable(self, lane: str, key: Mapping[str, Any], missing: Sequence[str]) -> None:
        self.unavailable_calls.append((lane, dict(key), list(missing)))


# ---------------------------------------------------------------------------
# 1. A bound capture records the live ranking in returned order
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lane", ["node", "edge"])
async def test_a_bound_capture_records_the_lane_ranking_the_search_returned(lane: str) -> None:
    capture = CandidateCapture()
    driver = _live_driver(lane)
    with _search_steps() as steps, capture_candidates(capture):
        found = await _search(lane, driver, _GROUPS)
    assert [item.uuid for item in found] == ["c", "b", "a"]
    assert len(driver.calls) == 3  # count, candidates, rows: one live search
    assert capture.ranking_items() == [
        {"key_sha256": _key_sha256(lane, _GROUPS), "ordinal": 0, "uuids": ["c", "b", "a"]}
    ]
    assert len(steps) == 1 and isinstance(steps[0], SearchStepRecord)
    assert steps[0].lane == _STEP_LANE[lane]
    assert [uuid for uuid, _, _ in steps[0].results] == ["c", "b", "a"]


# ---------------------------------------------------------------------------
# 2. A replay serves the recorded order; the live three steps do not run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lane", ["node", "edge"])
async def test_a_replay_serves_the_recorded_order_with_one_by_uuid_load(lane: str) -> None:
    ctx = _replay(lane, _GROUPS, ["b", "a", "c"])
    driver = _graph(lane)
    with _search_steps() as steps, bound_replay_context(ctx), capture_candidates(CandidateCapture()):
        found = await _search(lane, driver, _GROUPS)
    assert [item.uuid for item in found] == ["b", "a", "c"]  # not the loader's a, b, c
    assert len(driver.calls) == 1  # the by-uuid load only: no count, candidates or rows step
    query, params = driver.calls[0]
    _assert_by_uuid_load(lane, query)
    assert params["uuids"] == ["b", "a", "c"]
    assert "AS total" not in query and "$needles" not in query and "$ranked_uuids" not in query
    assert "WHERE n.uuid IN $uuids" in query or "WHERE e.uuid IN $uuids" in query
    assert steps == []  # a served ranking emits no step record
    assert ctx.served_rankings == {(_key_sha256(lane, _GROUPS), 0)}


@pytest.mark.parametrize("lane", ["node", "edge"])
async def test_a_replay_load_passes_the_group_ids_of_the_key(lane: str) -> None:
    ctx = _replay(lane, _GROUPS, ["b", "a", "c"])
    driver = _graph(lane)
    with bound_replay_context(ctx), capture_candidates(CandidateCapture()):
        found = await _search(lane, driver, _GROUPS)
    assert [item.uuid for item in found] == ["b", "a", "c"]
    query, params = driver.calls[0]
    assert "group_id IN $tenant_namespaces" in query
    assert params["tenant_namespaces"] == ["g"]


@pytest.mark.parametrize("lane", ["node", "edge"])
async def test_a_replay_load_without_group_ids_has_no_group_filter(lane: str) -> None:
    ctx = _replay(lane, None, ["b", "a", "c"])
    driver = _graph(lane)
    with bound_replay_context(ctx), capture_candidates(CandidateCapture()):
        found = await _search(lane, driver, None)
    assert [item.uuid for item in found] == ["b", "a", "c"]
    query, params = driver.calls[0]
    assert "group_id IN" not in query
    assert "tenant_namespaces" not in params


# ---------------------------------------------------------------------------
# 3. A served uuid the loader lacks is reported and dropped
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lane", ["node", "edge"])
async def test_a_served_uuid_the_loader_lacks_is_reported_and_left_out(lane: str) -> None:
    hook = _RecordingHook(served=["b", "a", "c"])
    driver = _graph(lane, uuids=("a", "b"))
    with _search_steps() as steps, fulltext_ranking(hook):
        found = await _search(lane, driver, _GROUPS)
    assert [item.uuid for item in found] == ["b", "a"]
    assert hook.ranking_calls == [(lane, _key(lane, _GROUPS))]
    assert hook.observed_calls == []  # a served ranking is not observed again
    assert hook.unavailable_calls == [(lane, _key(lane, _GROUPS), ["c"])]
    assert len(driver.calls) == 1 and steps == []


async def test_a_served_uuid_the_loader_lacks_diverges_in_a_replay() -> None:
    ctx = _replay("node", _GROUPS, ["b", "a", "c"])
    driver = _graph("node", uuids=("a", "b"))
    with _search_steps() as steps, bound_replay_context(ctx), capture_candidates(CandidateCapture()):
        with pytest.raises(ReplayDiverged) as caught:
            await _search("node", driver, _GROUPS)
    assert caught.value.outcome == "candidates"
    assert ctx.diverged is caught.value
    assert len(driver.calls) == 1  # the load only: the live lane never ran
    assert steps == []


# ---------------------------------------------------------------------------
# 4. An empty served ranking makes no query
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lane", ["node", "edge"])
async def test_an_empty_served_ranking_makes_no_query_and_returns_nothing(lane: str) -> None:
    ctx = _replay(lane, _GROUPS, [])
    driver = _graph(lane)
    with _search_steps() as steps, bound_replay_context(ctx), capture_candidates(CandidateCapture()):
        found = await _search(lane, driver, _GROUPS)
    assert found == []
    assert driver.calls == []
    assert steps == []


# ---------------------------------------------------------------------------
# 5. A served item outside the searched groups counts as missing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lane", ["node", "edge"])
async def test_a_served_uuid_outside_the_searched_groups_counts_as_missing(lane: str) -> None:
    hook = _RecordingHook(served=["b", "a", "c"])
    driver = _graph(lane, groups={"a": "g", "b": "g", "c": "other"})
    with fulltext_ranking(hook):
        found = await _search(lane, driver, _GROUPS)
    assert [item.uuid for item in found] == ["b", "a"]
    assert hook.unavailable_calls == [(lane, _key(lane, _GROUPS), ["c"])]
    query, params = driver.calls[0]
    assert "group_id IN $tenant_namespaces" in query and params["tenant_namespaces"] == ["g"]


# ---------------------------------------------------------------------------
# 6. No hook, and a hook with no ranking for the call
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lane", ["node", "edge"])
async def test_without_a_hook_the_lane_runs_live_and_records_nothing(lane: str) -> None:
    driver = _live_driver(lane)
    assert active_fulltext_ranking() is None
    with _search_steps() as steps:
        found = await _search(lane, driver, _GROUPS)
    assert active_fulltext_ranking() is None
    assert [item.uuid for item in found] == ["c", "b", "a"]
    assert len(driver.calls) == 3
    assert [step.lane for step in steps] == [_STEP_LANE[lane]]


@pytest.mark.parametrize("lane", ["node", "edge"])
async def test_a_hook_without_a_ranking_runs_live_unbound_and_observes_once(lane: str) -> None:
    hook = _RecordingHook()  # ranking returns None: run the search
    driver = _live_driver(lane)
    seen_active: list[object] = []

    def note_active(_step: Any) -> None:
        seen_active.append(active_fulltext_ranking())

    with _search_steps(note_active) as steps, fulltext_ranking(hook):
        found = await _search(lane, driver, _GROUPS)
    assert [item.uuid for item in found] == ["c", "b", "a"]
    assert len(driver.calls) == 3  # the live search ran once
    assert hook.ranking_calls == [(lane, _key(lane, _GROUPS))]
    assert hook.observed_calls == [(lane, _key(lane, _GROUPS), ["c", "b", "a"])]
    assert hook.unavailable_calls == []
    assert seen_active == [None]  # the hook is unbound while the live lane runs
    assert len(steps) == 1 and steps[0].lane == _STEP_LANE[lane]


# ---------------------------------------------------------------------------
# 7. The by-uuid loaders: one item per uuid, the first row wins
# ---------------------------------------------------------------------------


async def test_load_entities_by_uuid_keeps_the_first_of_duplicate_rows() -> None:
    driver = _LaneDriver(
        by_uuid_rows=[
            _entity_row("a", name="first"),
            _entity_row("a", name="second"),
            _entity_row("b"),
        ]
    )
    found = await load_entities_by_uuid(driver, ["a", "b"], None)
    assert list(found) == ["a", "b"]
    assert found["a"].name == "first"
    assert len(driver.calls) == 1
    query, params = driver.calls[0]
    _assert_by_uuid_load("node", query)
    assert params["uuids"] == ["a", "b"] and "tenant_namespaces" not in params


async def test_load_facts_by_uuid_keeps_the_first_of_duplicate_rows() -> None:
    driver = _LaneDriver(
        by_uuid_rows=[
            _fact_row("e1", fact="first"),
            _fact_row("e1", fact="second"),
            _fact_row("e2"),
        ]
    )
    found = await load_facts_by_uuid(driver, ["e1", "e2"], _GROUPS)
    assert list(found) == ["e1", "e2"]
    assert found["e1"].fact == "first"
    assert len(driver.calls) == 1
    query, params = driver.calls[0]
    _assert_by_uuid_load("edge", query)
    assert params["uuids"] == ["e1", "e2"] and params["tenant_namespaces"] == ["g"]
