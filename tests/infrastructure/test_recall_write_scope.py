"""#1369 (S3.2.3 F06): a scoped recall's write-backs stay inside its namespace.

`touch_retrieved_nodes`, `increment_edge_weights` and background rehydration were keyed on uuid
alone, so a foreign uuid handed to a recall scoped to namespace N refreshed, reinforced or
rehydrated something outside N. A recall with no namespace keeps updating everything it is handed.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from menhir.domain.models import FreshnessState
from menhir.domain.recall import adjacency_edge_pattern
from menhir.infrastructure.consolidation_queries import ConsolidationRepository
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.falkor_backend._consolidation_cypher_decay import (
    complete_rehydration_falkor,
    fetch_rehydration_state_falkor,
    increment_edge_weights_falkor,
)
from menhir.infrastructure.falkor_backend.consolidation import (
    FalkorConsolidationRepository,
)
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.services.lifecycle_service import LifecycleService
from menhir.services.recall_support import RecallSupportMixin
from tests.test_scalar_history_recall import _build_svc, _setup_search_and_metadata
from tests._erasure_fence_fakes import NoErase

SCOPE = "scope-a"
OTHER = "scope-b"


# ---------------------------------------------------------------------------
# Offline: the namespace reaches both writers, and both engines render the rule.
# ---------------------------------------------------------------------------


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", [SCOPE, None])
async def test_post_recall_updates_passes_the_namespace_to_both_writers(namespace) -> None:
    seen: dict[str, str | None] = {}

    def writer(name: str):
        def write(uuids: list[str], *, namespace: str | None = None) -> int:
            seen[name] = namespace
            return len(uuids)

        return write

    support = RecallSupportMixin()
    support.graph_adapter = SimpleNamespace(
        touch_retrieved_nodes=writer("nodes"), increment_edge_weights=writer("edges"),
    )
    support.lifecycle_service = None
    results = [SimpleNamespace(uuid=u, memory_type="SEMANTIC") for u in ("a", "b")]

    await support._post_recall_updates(results, {}, {("a", "b"): ["e"]}, namespace=namespace)

    assert seen == {"nodes": namespace, "edges": namespace}


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", [SCOPE, None])
async def test_recall_hands_its_namespace_to_the_write_backs(
    stub_graphiti_client, stub_memory_graph_adapter, monkeypatch, namespace,
) -> None:
    _setup_search_and_metadata(stub_graphiti_client, stub_memory_graph_adapter)
    for row in stub_memory_graph_adapter.candidate_metadata:
        row["namespace"] = SCOPE  # an explicit scope admits only stamped rows
    service = _build_svc(stub_graphiti_client, stub_memory_graph_adapter)
    seen: list[str | None] = []

    async def capture(top_results, metadata_by_uuid, edge_index, *, namespace=None) -> int:
        seen.append(namespace)
        return 0

    monkeypatch.setattr(service, "_post_recall_updates", capture)

    await service.recall("test query", namespace=namespace)

    assert seen == [namespace]


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", [SCOPE, None])
async def test_a_scheduled_rehydration_carries_the_recalls_namespace(namespace) -> None:
    seen: list[dict[str, Any]] = []

    async def rehydrate_node(node_uuid: str, new_context: str | None = None, **kwargs: Any) -> bool:
        seen.append({"node_uuid": node_uuid, **kwargs})
        return True

    support = RecallSupportMixin()
    support.graph_adapter = SimpleNamespace(
        touch_retrieved_nodes=lambda uuids, *, namespace=None: len(uuids),
    )
    support.lifecycle_service = SimpleNamespace(rehydrate_node=rehydrate_node)
    support._rehydration_closed = False
    support._rehydration_tasks = set()
    results = [SimpleNamespace(uuid="a", memory_type="SEMANTIC")]
    metadata = {"a": {"freshness": FreshnessState.COMPRESSED}}

    await support._post_recall_updates(results, metadata, {}, namespace=namespace)
    await asyncio.gather(*support._rehydration_tasks)

    scope = {} if namespace is None else {"namespace": namespace}
    assert seen == [{"node_uuid": "a", "source_node_uuid": None, **scope}]


class _RehydrationGraph(NoErase):
    """A node whose namespace-filtered state read answers ``found``."""

    def __init__(self, freshness: str, *, found: bool, original: str | None = None) -> None:
        self.freshness = freshness
        self.found = found
        self.original = original
        self.state_kwargs: list[dict[str, Any]] = []
        self.completions: list[dict[str, Any]] = []

    def fetch_candidate_metadata(self, uuids: list[str]) -> list[dict[str, Any]]:
        return [{"uuid": uuids[0], "freshness": self.freshness}]

    def fetch_rehydration_state(self, node_uuid: str, **kwargs: Any) -> dict[str, Any]:
        self.state_kwargs.append(kwargs)
        return {"content": "gist", "original_content": self.original, "found": self.found}

    def complete_rehydration(
        self, node_uuid: str, updated_content: str | None = None, **kwargs: Any
    ) -> bool:
        self.completions.append({"content": updated_content, **kwargs})
        return True


class _RecordingPending:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def complete(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append("complete")

    def upsert(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append("upsert")


class _MergeLLM:
    async def merge_content(self, existing: str, context: str) -> str:
        return f"{existing} + {context}"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("freshness", [FreshnessState.COMPRESSED, FreshnessState.ACTIVE])
async def test_rehydrate_leaves_a_node_outside_the_namespace_alone(
    stub_graphiti_client, freshness,
) -> None:
    graph, pending = _RehydrationGraph(freshness, found=False), _RecordingPending()
    service = LifecycleService(
        graph_adapter=graph, graphiti_client=stub_graphiti_client, llm=None,
        pending_actions=pending,
    )

    assert await service.rehydrate_node("n", namespace=SCOPE) is False

    assert graph.state_kwargs == [{"namespace": SCOPE}]
    assert graph.completions == []
    assert pending.calls == []


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", [SCOPE, None])
@pytest.mark.parametrize("context", [None, "news"])
async def test_rehydrate_hands_the_namespace_to_the_completion(
    stub_graphiti_client, namespace, context,
) -> None:
    graph = _RehydrationGraph(FreshnessState.COMPRESSED, found=True)
    service = LifecycleService(
        graph_adapter=graph, graphiti_client=stub_graphiti_client, llm=_MergeLLM(),
        pending_actions=_RecordingPending(),
    )

    assert await service.rehydrate_node("n", new_context=context, namespace=namespace) is True

    scope = {} if namespace is None else {"namespace": namespace}
    assert graph.state_kwargs == [scope]
    assert len(graph.completions) == 1
    assert {k: v for k, v in graph.completions[0].items() if k == "namespace"} == scope


class _RecordingNeo4j:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        return []


class _RecordingFalkor(_RecordingNeo4j):
    cypher_engine = "falkor"


@pytest.mark.unit
@pytest.mark.parametrize("repo_type", [_RecordingNeo4j, _RecordingFalkor])
def test_the_node_touch_carries_the_scope_predicate(repo_type) -> None:
    repo = repo_type()

    MemoryQueryRepository(repo).touch_retrieved_nodes(["n"], namespace=SCOPE)

    query, params = repo.calls[0]
    assert "coalesce(n.namespace, n.group_id, '') IN $tenant_namespaces" in query
    assert "n.namespace IS NOT NULL OR n.group_id IS NOT NULL" in query
    assert params["tenant_namespaces"] == [SCOPE]


def _write_edges(repo: Any, uuids: list[str], namespace: str | None) -> int:
    if getattr(repo, "cypher_engine", None) == "falkor" or isinstance(repo, FalkorLiteRepository):
        return increment_edge_weights_falkor(repo, uuids, namespace=namespace)
    return ConsolidationRepository(repo).increment_edge_weights(uuids, namespace=namespace)


@pytest.mark.unit
@pytest.mark.parametrize("repo_type", [_RecordingNeo4j, _RecordingFalkor])
def test_the_edge_ratchet_carries_the_scope_rule(repo_type) -> None:
    repo = repo_type()

    _write_edges(repo, ["e"], SCOPE)

    query, params = repo.calls[0]
    assert f"MATCH (a)-[r:{adjacency_edge_pattern()}]->(b)" in query
    for variable in ("a", "b", "r"):
        assert f"coalesce({variable}.namespace, {variable}.group_id, '') IN $tenant_namespaces" in query
    assert "r.namespace IS NULL AND r.group_id IS NULL" in query
    assert "$default_silo_spellings" in query
    assert params["tenant_namespaces"] == [SCOPE]
    assert params["default_silo_spellings"] == ["default", ""]


@pytest.mark.unit
@pytest.mark.parametrize("repo_type", [_RecordingNeo4j, _RecordingFalkor])
def test_an_unscoped_edge_ratchet_keeps_the_unfiltered_match(repo_type) -> None:
    repo = repo_type()

    _write_edges(repo, ["e"], None)

    query, params = repo.calls[0]
    assert f"MATCH ()-[r:{adjacency_edge_pattern()}]->()" in query
    assert "tenant_namespaces" not in query
    assert "tenant_namespaces" not in params


@pytest.mark.unit
@pytest.mark.parametrize("namespace", [SCOPE, None])
@pytest.mark.parametrize("repo_type", [_RecordingNeo4j, _RecordingFalkor])
def test_the_rehydration_queries_carry_the_scope_predicate(repo_type, namespace) -> None:
    repo = repo_type()
    completion = {"read_summary": "s", "read_base": "b", "namespace": namespace, "read_epoch": 0}
    if repo_type is _RecordingFalkor:
        fetch_rehydration_state_falkor(repo, "n", namespace=namespace)
        complete_rehydration_falkor(repo, "n", **completion)
    else:
        ConsolidationRepository(repo).fetch_rehydration_state("n", namespace=namespace)
        ConsolidationRepository(repo).complete_rehydration("n", **completion)

    (state_query, state_params), (query, params) = repo.calls
    predicate = "coalesce(n.namespace, n.group_id, '') IN $tenant_namespaces"
    expected = None if namespace is None else [namespace]
    state_match, _ = state_query.split("RETURN CASE", 1)
    assert predicate in state_match
    assert state_params["tenant_namespaces"] == expected
    assert params["tenant_namespaces"] == expected
    if repo_type is _RecordingFalkor:
        deciding = query.split("WITH n, count(_rv)")[1].split("SET n.content")[0]
        assert predicate in deciding
    else:
        before_lock, after_lock = query.split("SET n._decay_compress_lock")
        assert predicate in before_lock
        assert predicate in after_lock.split("SET n.content")[0]


class _RecordingRepository:
    def __init__(self) -> None:
        self.seen: dict[str, str | None] = {}

    def touch_retrieved_nodes(self, uuids: list[str], *, namespace: str | None = None) -> int:
        self.seen["touch"] = namespace
        return 0

    def increment_edge_weights(self, uuids: list[str], *, namespace: str | None = None) -> int:
        self.seen["edges"] = namespace
        return 0

    def fetch_rehydration_state(self, uuid: str, *, namespace: str | None = None) -> dict:
        self.seen["state"] = namespace
        return {}

    def complete_rehydration(self, *args: Any, namespace: str | None = None, **kwargs: Any) -> bool:
        self.seen["completion"] = namespace
        return False


@pytest.mark.unit
def test_the_adapter_forwards_the_namespace() -> None:
    repo = _RecordingRepository()
    adapter = MemoryGraphAdapter.__new__(MemoryGraphAdapter)
    adapter._memory_queries = repo
    adapter._consolidation = repo

    adapter.touch_retrieved_nodes(["n"], namespace=SCOPE)
    adapter.increment_edge_weights(["e"], namespace=SCOPE)
    adapter.fetch_rehydration_state("n", namespace=SCOPE)
    adapter.complete_rehydration("n", read_summary="s", read_base="b", namespace=SCOPE, read_epoch=0)

    assert repo.seen == dict.fromkeys(("touch", "edges", "state", "completion"), SCOPE)


@pytest.mark.unit
@pytest.mark.parametrize(
    "call",
    [
        lambda repo: repo.increment_edge_weights(["e"], namespace=SCOPE),
        lambda repo: repo.fetch_rehydration_state("n", namespace=SCOPE),
        lambda repo: repo.complete_rehydration(
            "n", read_summary="s", read_base="b", namespace=SCOPE, read_epoch=0
        ),
    ],
    ids=["edges", "state", "completion"],
)
def test_the_falkor_wrapper_forwards_the_namespace(call) -> None:
    repo = _RecordingFalkor()

    call(FalkorConsolidationRepository(repo))

    assert repo.calls[0][1]["tenant_namespaces"] == [SCOPE]


# ---------------------------------------------------------------------------
# Online: which rows change, on a real graph.
# ---------------------------------------------------------------------------


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "recall-write-scope.rdb")
    try:
        yield repo
    finally:
        repo.close()


#: uuid -> the stamp (namespace and group_id) stored on the node or relationship; None is unstamped.
NODES = {"in1": SCOPE, "in2": SCOPE, "out1": OTHER, "out2": OTHER, "bare": None, "d1": "", "d2": "default"}
EDGES = {
    "stamped": ("in1", "in2", SCOPE),
    "legacy": ("in1", "in2", None),
    "foreign-stamp": ("in1", "in2", OTHER),
    "foreign": ("out1", "out2", OTHER),
    "legacy-crossing": ("in1", "out1", None),
    "legacy-default": ("d1", "d2", None),
}


def _stamp_properties(stamp: str | None) -> str:
    return "" if stamp is None else f", namespace: '{stamp}', group_id: '{stamp}'"


def _seed(repo: Any) -> None:
    repo.execute("MATCH (n) DETACH DELETE n")
    for uuid, stamp in NODES.items():
        repo.execute(f"CREATE (:Entity {{uuid: '{uuid}'{_stamp_properties(stamp)}}})")
    for uuid, (source, target, stamp) in EDGES.items():
        repo.execute(
            f"MATCH (a:Entity {{uuid: '{source}'}}), (b:Entity {{uuid: '{target}'}}) "
            f"CREATE (a)-[:RELATES_TO {{uuid: '{uuid}', weight: 1.0{_stamp_properties(stamp)}}}]->(b)"
        )


def _touched_nodes(repo: Any) -> set[str]:
    rows = repo.execute("MATCH (n) WHERE n.last_accessed IS NOT NULL RETURN n.uuid AS uuid")
    return {row["uuid"] for row in rows}


def _reinforced_edges(repo: Any) -> set[str]:
    rows = repo.execute(
        "MATCH ()-[r]->() RETURN r.uuid AS uuid, r.weight AS weight, "
        "r.last_traversed IS NOT NULL AS traversed"
    )
    changed = {row["uuid"] for row in rows if row["traversed"]}
    for row in rows:
        assert float(row["weight"]) == pytest.approx(1.1 if row["uuid"] in changed else 1.0), row
    return changed


@pytest.mark.online
@pytest.mark.parametrize(
    ("namespace", "expected"),
    [
        (SCOPE, {"in1", "in2"}),
        ("default", {"d1", "d2"}),
        (None, set(NODES)),
    ],
)
def test_a_touch_stays_inside_the_recalls_namespace(store: Any, namespace, expected) -> None:
    _seed(store)

    count = MemoryQueryRepository(store).touch_retrieved_nodes(list(NODES), namespace=namespace)

    assert _touched_nodes(store) == expected
    assert count == len(expected)


@pytest.mark.online
@pytest.mark.parametrize(
    ("namespace", "expected"),
    [
        (SCOPE, {"stamped", "legacy"}),
        ("default", {"legacy-default"}),
        (None, set(EDGES)),
    ],
)
def test_reinforcement_stays_inside_the_recalls_namespace(store: Any, namespace, expected) -> None:
    _seed(store)

    count = _write_edges(store, list(EDGES), namespace)

    assert _reinforced_edges(store) == expected
    assert count == len(expected)


#: (recall namespace, node stamps, whether the node is that recall's to rehydrate)
REHYDRATIONS = {
    "in-scope": (SCOPE, {"namespace": SCOPE, "group_id": SCOPE}, True),
    "foreign": (SCOPE, {"namespace": OTHER, "group_id": OTHER}, False),
    "unstamped": (SCOPE, {}, False),
    "group-only": (SCOPE, {"group_id": SCOPE}, True),
    "foreign-group-only": (SCOPE, {"group_id": OTHER}, False),
    "default-blank": ("default", {"namespace": "", "group_id": ""}, True),
    "default-named": ("default", {"namespace": "default", "group_id": "default"}, True),
    "default-foreign": ("default", {"namespace": OTHER, "group_id": OTHER}, False),
    "unscoped": (None, {"namespace": OTHER, "group_id": OTHER}, True),
    "unscoped-unstamped": (None, {}, True),
}


@pytest.mark.online
@pytest.mark.parametrize("restored", [None, "the body"], ids=["flip", "restore"])
@pytest.mark.parametrize("case", list(REHYDRATIONS))
def test_rehydration_stays_inside_the_recalls_namespace(store: Any, case, restored) -> None:
    namespace, stamps, mine = REHYDRATIONS[case]
    uid = str(uuid4())
    store.execute(
        "CREATE (:Entity {uuid: $u, scope: 'PERSISTENT', freshness: 'COMPRESSED', "
        "content: 'gist', original_content: 'the body'})",
        params={"u": uid},
    )
    for key, value in stamps.items():
        store.execute(
            f"MATCH (n:Entity {{uuid: $u}}) SET n.{key} = $v", params={"u": uid, "v": value}
        )
    properties = "MATCH (n:Entity {uuid: $u}) RETURN properties(n) AS p"
    before = dict(store.execute(properties, params={"u": uid})[0]["p"])
    adapter = MemoryGraphAdapter(neo4j=store)

    state = adapter.fetch_rehydration_state(uid, namespace=namespace)
    updated = adapter.complete_rehydration(
        uid, restored, read_summary="gist", read_base="the body", namespace=namespace,
        read_epoch=0,
    )

    after = dict(store.execute(properties, params={"u": uid})[0]["p"])
    assert state["found"] is mine
    assert updated is mine
    if not mine:
        assert after == before
        return
    assert after["freshness"] == "ACTIVE"
    assert after["content"] == (restored or "gist")
