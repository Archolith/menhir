"""Namespace scope of the invalidation guard's lookups and the kept-conflict write contract."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from graphiti_core.edge_invalidation import EdgeInvalidationDecision, EdgeInvalidationReason

from menhir.domain.namespace import tenant_scope_params
from menhir.infrastructure import graphiti_edge_invalidation as guard
from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.infrastructure.graphiti_edge_invalidation import (
    _STORED_EDGE_SOURCE_CYPHER,
    KEPT_CONFLICT_CYPHER,
    KEPT_CONFLICT_CYPHER_NATIVE,
    InvalidationGuardState,
    KeptEdge,
    MenhirEdgeInvalidationHook,
    _is_falkor_driver,
    _records,
    invalidation_guard_state,
    kept_conflict_rows,
    kept_conflict_statement,
    record_kept_conflicts_in_tx,
)

INVALIDATE = EdgeInvalidationDecision.INVALIDATE
KEEP = EdgeInvalidationDecision.KEEP
_NS_KEY = "tenant_namespaces"


class ScopedDriver:
    """Answers a stored-source lookup only for the namespace the query is scoped to."""

    def __init__(self, stored: dict[tuple[str, str], str | None], *, raises: bool = False):
        self.stored = stored
        self.raises = raises

    async def execute_query(self, cypher: str, **kw):
        if self.raises:
            raise RuntimeError("down")
        spellings = kw[_NS_KEY]
        rows = [
            {"source": src}
            for (group, uid), src in self.stored.items()
            if uid == kw["uuid"] and (spellings is None or group in spellings)
        ]
        return SimpleNamespace(records=rows)


def _edge(uuid: str, group_id: str = "ns-a", fact: str = ""):
    return SimpleNamespace(uuid=uuid, group_id=group_id, fact=fact)


def _ctx(target, cause, reason=EdgeInvalidationReason.CONTRADICTION):
    return SimpleNamespace(
        target_edge=target, cause_edge=cause, reason=reason, target_is_new=False
    )


async def _decide(driver, context, state, **hook_kw):
    token = invalidation_guard_state.set(state)
    try:
        return await MenhirEdgeInvalidationHook(driver, **hook_kw).decide_edge_invalidation(context)
    finally:
        invalidation_guard_state.reset(token)


@pytest.mark.unit
async def test_stored_source_lookup_never_reads_another_namespace():
    # The cause uuid exists only in ns-b (human). In ns-a it is an edge this call extracted,
    # so it carries the agent call's source and must not end ns-a's stored human edge.
    driver = ScopedDriver({("ns-a", "T"): "user", ("ns-b", "C"): "user"})
    state = InvalidationGuardState(owner="o", source="claude-code")
    assert await _decide(driver, _ctx(_edge("T"), _edge("C")), state) is KEEP
    assert state.kept[0].cause_source == "claude-code"


@pytest.mark.unit
async def test_source_cache_is_keyed_by_namespace_and_uuid():
    driver = ScopedDriver({("ns-a", "E"): "user", ("ns-b", "E"): "claude-code"})
    state = InvalidationGuardState(owner="o", source="s")
    hook = MenhirEdgeInvalidationHook(driver)
    assert (await hook._stored_source(state, _edge("E", "ns-a")))[1] == "user"
    assert (await hook._stored_source(state, _edge("E", "ns-b")))[1] == "claude-code"
    assert set(state.stored_sources) == {("ns-a", "E"), ("ns-b", "E")}


@pytest.mark.unit
async def test_unstamped_stored_cause_does_not_inherit_the_human_call_source():
    driver = ScopedDriver({("ns-a", "T"): "user", ("ns-a", "C"): None})
    state = InvalidationGuardState(owner="o", source="user")
    assert await _decide(driver, _ctx(_edge("T"), _edge("C")), state) is KEEP


@pytest.mark.unit
async def test_unknown_cause_still_takes_the_call_source():
    driver = ScopedDriver({("ns-a", "T"): "user"})
    state = InvalidationGuardState(owner="o", source="user")
    assert await _decide(driver, _ctx(_edge("T"), _edge("C")), state) is INVALIDATE


@pytest.mark.unit
async def test_fail_closed_decision_still_records_a_conflict():
    state = InvalidationGuardState(owner="o", source="s")
    result = await _decide(ScopedDriver({}, raises=True), _ctx(_edge("T"), _edge("C")), state)
    assert result is KEEP
    (kept,) = state.kept
    assert (kept.kept_edge_uuid, kept.cause_edge_uuid, kept.kept_by) == ("T", "C", "error")


@pytest.mark.unit
async def test_statement_order_tolerates_a_context_without_episode():
    driver = ScopedDriver({})
    state = InvalidationGuardState(owner="o", source="s")
    context = _ctx(_edge("T"), _edge("C"), EdgeInvalidationReason.NEWER_CANDIDATE)
    assert not hasattr(context, "episode")
    result = await _decide(driver, context, state, statement_order=True)
    assert result is INVALIDATE


@pytest.mark.unit
@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ((), []),
        ([], []),
        (([], None, None), []),
        (([{"a": 1}], None, None), [{"a": 1}]),
        ([{"a": 1}], [{"a": 1}]),
        (SimpleNamespace(records=[{"a": 1}]), [{"a": 1}]),
    ],
)
def test_records_accepts_every_driver_result_shape(result, expected):
    assert _records(result) == expected


@pytest.mark.unit
def test_is_falkor_driver_uses_the_provider_not_the_class_name():
    from graphiti_core.driver.driver import GraphProvider

    class Anything:
        provider = GraphProvider.FALKORDB

    class FalkorNamedNeo4j:
        provider = GraphProvider.NEO4J

    assert _is_falkor_driver(Anything())
    assert not _is_falkor_driver(FalkorNamedNeo4j())


def _kept(group_id: str = "", kept: str = "K", cause: str = "C") -> KeptEdge:
    return KeptEdge(
        reason="contradiction", kept_edge_uuid=kept, kept_group_id=group_id, kept_fact="f",
        cause_edge_uuid=cause, cause_fact="g", cause_source="agent",
    )


@pytest.mark.unit
def test_conflict_uuid_separates_namespaces_and_stamps_namespace():
    (a,) = kept_conflict_rows([_kept("ns-a")])
    (b,) = kept_conflict_rows([_kept("ns-b")])
    (default,) = kept_conflict_rows([_kept("")])
    assert a["uuid"] != b["uuid"]
    assert (a["namespace"], default["namespace"]) == ("ns-a", "default")
    # The default silo keeps its pre-existing derived uuid (no group prefix).
    assert default["uuid"] == str(
        uuid5(NAMESPACE_URL, "menhir:edge-conflict:K:C")
    )


@pytest.mark.unit
async def test_in_tx_conflict_write_is_bounded_by_a_timeout(monkeypatch):
    monkeypatch.setattr(guard, "_RECORD_TIMEOUT_S", 0.01)

    async def hang(cypher, params):
        await asyncio.sleep(5)

    with pytest.raises(asyncio.TimeoutError):
        await record_kept_conflicts_in_tx(hang, [_kept()])


class _FalkorRepo:
    cypher_engine = "falkor"


class _Tx:
    def __init__(self, *, falkor: bool = False):
        self.calls: list[tuple[str, dict]] = []
        if falkor:
            self._falkor_repo = _FalkorRepo()

    def execute(self, query, params):
        self.calls.append((query, params))
        return []


@pytest.mark.unit
async def test_fence_extra_picks_the_dialect_from_its_own_tx():
    client = object.__new__(GraphitiClient)
    state = InvalidationGuardState(owner="o", source="s", kept=[_kept()])
    extra = client._kept_conflicts_extra(state)
    for falkor, expected in ((False, KEPT_CONFLICT_CYPHER), (True, KEPT_CONFLICT_CYPHER_NATIVE)):
        tx = _Tx(falkor=falkor)
        await extra(tx, episode_uuid="e", entity_edge_uuids=[])
        ((cypher, params),) = tx.calls
        assert cypher == expected
        assert ("now" in params) is falkor


@pytest.mark.unit
async def test_unfenced_conflict_write_copies_no_fact_text():
    class Driver:
        def __init__(self):
            self.rows = []

        async def execute_query(self, cypher, **kw):
            self.rows += kw["rows"]
            return SimpleNamespace(records=[])

    driver = Driver()
    client = object.__new__(GraphitiClient)
    client.client = SimpleNamespace(driver=driver)
    state = InvalidationGuardState(owner="o", source="s", kept=[_kept("ns-a")])
    await client._record_kept_conflicts(state, "ep-1")
    (row,) = driver.rows
    assert (row["kept_fact"], row["cause_fact"]) == ("", "")
    assert (row["kept_edge_uuid"], row["cause_edge_uuid"]) == ("K", "C")


@pytest.mark.unit
async def test_unfenced_conflict_write_failure_is_logged_with_ids_and_counted(caplog, monkeypatch):
    from menhir.infrastructure import graphiti_client_add_episode as mod

    events: list[dict] = []
    monkeypatch.setattr(mod, "record_lifecycle_event", lambda **kw: events.append(kw))

    class Driver:
        async def execute_query(self, cypher, **kw):
            raise RuntimeError("down")

    client = object.__new__(GraphitiClient)
    client.client = SimpleNamespace(driver=Driver())
    state = InvalidationGuardState(owner="o", source="s", kept=[_kept("ns-a")])
    await client._record_kept_conflicts(state, "ep-9")
    assert [(e["event"], e["state"], e["episode_uuid"]) for e in events] == [
        ("kept_conflict_write_failed", "failed", "ep-9")
    ]
    assert "ep-9" in caplog.text and "'K', 'C'" in caplog.text


# ---- both engines ----


@pytest.fixture(params=["neo4j", "falkor"])
def engine_repo(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[tuple[str, object]]:
    if request.param == "neo4j":
        yield "neo4j", request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        from menhir.infrastructure.falkor import FalkorLiteRepository

        repo = FalkorLiteRepository(tmp_path / "scope.rdb")
        try:
            yield "falkor", repo
        finally:
            repo.close()


def _write(repo, native: bool, kept: list[KeptEdge], episode: str | None) -> None:
    cypher, params = kept_conflict_statement(kept, episode, native=native)
    repo.execute(cypher, params)


@pytest.mark.online
def test_stored_source_cypher_is_namespace_scoped_on_both_engines(engine_repo) -> None:
    _, repo = engine_repo
    uid = uuid4().hex
    for group, source in (("ns-a", "user"), ("ns-b", "claude-code")):
        repo.execute(
            "CREATE (:Entity {uuid:$a})-[:RELATES_TO {uuid:$u, group_id:$g, source:$s}]->"
            "(:Entity {uuid:$b})",
            {"a": uuid4().hex, "b": uuid4().hex, "u": uid, "g": group, "s": source},
        )
    for group, source in (("ns-a", "user"), ("ns-b", "claude-code")):
        rows = repo.execute(
            _STORED_EDGE_SOURCE_CYPHER, {"uuid": uid, **tenant_scope_params(group)}
        )
        assert [r["source"] for r in rows] == [source]
    assert repo.execute(
        _STORED_EDGE_SOURCE_CYPHER, {"uuid": uid, **tenant_scope_params("ns-c")}
    ) == []


@pytest.mark.online
def test_kept_conflict_write_accumulates_episodes_and_is_idempotent(engine_repo) -> None:
    engine, repo = engine_repo
    native = engine == "falkor"
    kept_uuid, group = uuid4().hex, f"ns-{uuid4().hex[:8]}"
    kept = [_kept(group, kept_uuid, "C")]
    (row,) = kept_conflict_rows(kept)
    _write(repo, native, kept, None)
    _write(repo, native, kept, "ep-1")
    _write(repo, native, kept, "ep-1")
    _write(repo, native, kept, "ep-2")
    (stored,) = repo.execute(
        "MATCH (c:EdgeInvalidationConflict {uuid:$u}) RETURN c.cause_episode_uuids AS eps, "
        "c.seen_count AS seen, c.namespace AS ns, c.status AS status",
        {"u": row["uuid"]},
    )
    assert list(stored["eps"]) == ["ep-1", "ep-2"]
    assert (stored["seen"], stored["ns"], stored["status"]) == (4, group, "unresolved")
    repo.execute("MATCH (c:EdgeInvalidationConflict {uuid:$u}) DELETE c", {"u": row["uuid"]})


@pytest.mark.online
def test_resighting_a_legacy_uuid_record_updates_it_instead_of_duplicating(engine_repo) -> None:
    engine, repo = engine_repo
    native = engine == "falkor"
    kept_uuid, group = uuid4().hex, f"ns-{uuid4().hex[:8]}"
    legacy_uuid = str(uuid5(NAMESPACE_URL, f"menhir:edge-conflict:{kept_uuid}:C"))
    # Written before the uuid carried the group; an operator already resolved it.
    repo.execute(
        "CREATE (:EdgeInvalidationConflict {uuid:$u, kept_edge_uuid:$k, cause_edge_uuid:'C', "
        "group_id:$g, status:'resolved', seen_count:3, cause_episode_uuids:['old']})",
        {"u": legacy_uuid, "k": kept_uuid, "g": group},
    )
    _write(repo, native, [_kept(group, kept_uuid, "C")], "ep-new")
    rows = repo.execute(
        "MATCH (c:EdgeInvalidationConflict {kept_edge_uuid:$k, cause_edge_uuid:'C'}) "
        "RETURN c.uuid AS uuid, c.status AS status, c.seen_count AS seen, "
        "c.cause_episode_uuids AS eps",
        {"k": kept_uuid},
    )
    assert len(rows) == 1
    (row,) = rows
    assert (row["uuid"], row["status"], row["seen"]) == (legacy_uuid, "resolved", 4)
    assert list(row["eps"]) == ["old", "ep-new"]
    repo.execute("MATCH (c:EdgeInvalidationConflict {kept_edge_uuid:$k}) DELETE c", {"k": kept_uuid})
