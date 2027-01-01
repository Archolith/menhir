"""Defensive contract tests for the bounded search admission gates."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from menhir.infrastructure.base.graph_reads import ENTITY_SEARCH_ADMISSION_QUERY
from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J, CypherDialect
from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.infrastructure.live_visibility_cypher import similar_count_admission_query
from menhir.infrastructure.memory_queries import MemoryQueryRepository

pytestmark = pytest.mark.unit


def _node(uid: str) -> SimpleNamespace:
    return SimpleNamespace(uuid=uid, name="discovery hint", labels=["Entity"])


def _wrapper(nodes: list[SimpleNamespace], eligible: list[dict]) -> GraphitiClient:
    driver = SimpleNamespace(execute_query=AsyncMock(return_value=(eligible, None, None)))
    return GraphitiClient(client=SimpleNamespace(
        driver=driver,
        search_=AsyncMock(return_value=SimpleNamespace(
            nodes=nodes, node_reranker_scores=[0.9, 0.8, 0.7, 0.6, 0.5][:len(nodes)],
        )),
    ))


@pytest.mark.asyncio
async def test_explicit_empty_group_skips_all_search_entry_points() -> None:
    wrapper = _wrapper([], [])
    assert await wrapper.search_scored("fixture", group_ids=[]) == []
    assert await wrapper.search_ranked_by_method(
        "fixture", methods=["bm25", "cosine_similarity"], group_ids=[],
    ) == {"bm25": [], "cosine_similarity": []}
    assert await wrapper.count_similar_by_cosine(
        "fixture", exclude_uuid="self", min_cosine=0.5, group_ids=[],
    ) == 0
    wrapper.client.search_.assert_not_called()
    wrapper.client.driver.execute_query.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("lane", ["fused", "bm25-only", "isolated"])
async def test_entity_gate_returns_checked_names_only_and_preserves_rank(
    lane: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from graphiti_core.search import search_utils

    nodes = [_node(i) for i in ("withheld", "live-first", "future", "live-second", "invalid-date")]
    wrapper = _wrapper(nodes, [
        {"uuid": "live-second", "name": "Second checked name"},
        {"uuid": "future", "name": "Future", "valid_at": "2999-12-01T00:00:00Z"},
        {"uuid": "live-first", "name": "First checked name", "valid_at": "2020-01-01T00:00:00Z"},
        {"uuid": "invalid-date", "name": "Unknown", "valid_at": "not-a-date"},
    ])
    if lane == "isolated":
        bm25 = AsyncMock(return_value=nodes)
        monkeypatch.setattr(search_utils, "node_fulltext_search", bm25)
        assert await wrapper.search_ranked_by_method(
            "fixture", methods=["bm25"], group_ids=[""],
        ) == {"bm25": [
            ("live-first", "First checked name"), ("future", "Future"),
            ("live-second", "Second checked name"),
        ]}
        assert bm25.await_args.args[3] == [""]
    else:
        if lane == "bm25-only":
            wrapped_result = wrapper.client.search_.return_value
            wrapper.client.search_.side_effect = [RuntimeError("Invalid input for vector.similarity.cosine(): The supplied vectors do not have the same number of dimensions."), wrapped_result]
        got = await wrapper.search_scored("fixture", group_ids=[""])
        assert got == [
            ("live-first", "First checked name", 0.8), ("future", "Future", 0.7),
            ("live-second", "Second checked name", 0.6),
        ]
        assert wrapper.client.search_.await_args.kwargs["group_ids"] == [""]

    execute = wrapper.client.driver.execute_query
    execute.assert_awaited_once()
    assert execute.await_args.kwargs == {
        "uuids": [node.uuid for node in nodes], "tenant_namespaces": ["default", ""],
    }
    query = execute.await_args.args[0]
    assert "n.uuid IN $uuids" in query
    assert "n.namespace IS NOT NULL OR n.group_id IS NOT NULL" in query
    assert "ErasureMarker" in query and "erasing_ops" in query and "rederive_pending" in query


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "returned", "expected"), [(3, ["a"], 1), (2, ["a"], -1), (2, ["a", "b"], 2)])
async def test_cosine_count_reports_uncertain_saturated_probe_as_unavailable(
    limit: int, returned: list[str], expected: int,
) -> None:
    wrapper = _wrapper([_node("a"), _node("b"), _node("self")], [{"uuid": i} for i in returned])
    result = await wrapper.count_similar_by_cosine(
        "fixture", exclude_uuid="self", min_cosine=0.5, limit=limit, group_ids=["named"],
    )
    assert result == expected
    assert wrapper.client.driver.execute_query.await_args.kwargs == {
        "uuids": ["a", "b"], "tenant_namespaces": ["named"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("live", "dead", "limit", "expected"), [
    (0, 2, 50, 0),   # only look-alikes no longer in use: the memory is unique
    (2, 3, 50, 2),
    (9, 3, 11, -1),  # full probe: live neighbors may lie beyond the cap
    (10, 2, 11, 10),  # full probe, but ten already decide every sharpness gate
    (11, 1, 11, 11),
])
async def test_cosine_count_leaves_out_memories_no_longer_in_use(
    live: int, dead: int, limit: int, expected: int,
) -> None:
    rows = [{"uuid": f"dead{i}", "live": False} for i in range(dead)]
    rows += [{"uuid": f"live{i}", "live": True} for i in range(live)]
    wrapper = _wrapper([], rows)
    wrapper.client.search_.return_value = SimpleNamespace(
        nodes=[_node(row["uuid"]) for row in rows], node_reranker_scores=[0.9] * len(rows),
    )
    assert await wrapper.count_similar_by_cosine(
        "fixture", exclude_uuid="self", min_cosine=0.5, limit=limit, group_ids=["named"],
    ) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("live", "expected"), [(9, -1), (10, 10)])
async def test_cosine_count_full_probe_with_self_dead_and_unverified_rows(live: int, expected: int) -> None:
    rows = [{"uuid": f"live{i}", "live": True} for i in range(live)] + [{"uuid": "dead", "live": False}]
    wrapper = _wrapper([], rows)
    returned = [*(row["uuid"] for row in rows), "unverified", "self"]
    wrapper.client.search_.return_value = SimpleNamespace(
        nodes=[_node(uuid) for uuid in returned], node_reranker_scores=[0.9] * len(returned),
    )
    assert await wrapper.count_similar_by_cosine(
        "fixture", exclude_uuid="self", min_cosine=0.5, limit=len(returned) - 1, group_ids=["named"],
    ) == expected


@pytest.mark.asyncio
async def test_search_leaves_out_a_memory_a_resolve_removed() -> None:
    """#1976: the correlation scan would pair a live memory with it, or stop at it."""
    wrapper = _wrapper([_node("removed"), _node("live")], [
        {"uuid": "removed", "name": "Removed", "removed": True},
        {"uuid": "live", "name": "Live", "removed": False},
    ])
    hits = await wrapper.search_scored("fixture", group_ids=["named"])
    assert hits == [("live", "Live", 0.8)]
    assert hits.ranked_removed is True  # the scan asks again for ranks without it


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_lane", [None, "node_fulltext_search", "node_similarity_search"])
async def test_a_removed_memory_does_not_lower_the_rank_of_a_live_one(
    monkeypatch: pytest.MonkeyPatch, failed_lane: str | None,
) -> None:
    """#1976: 0.67 for the third place is below the conflict band, so the contradiction was missed."""
    from graphiti_core.search import search_utils

    nodes = [_node("self"), _node("removed"), _node("live")]
    wrapper = _wrapper(nodes, [
        {"uuid": "self", "name": "Self"},
        {"uuid": "removed", "name": "Removed", "removed": True},
        {"uuid": "live", "name": "Live"},
    ])
    for lane in ("node_fulltext_search", "node_similarity_search"):
        effect = RuntimeError("lane down") if lane == failed_lane else None
        monkeypatch.setattr(search_utils, lane, AsyncMock(return_value=nodes, side_effect=effect))
    monkeypatch.setattr(wrapper, "embed_query", AsyncMock(return_value=[0.1]))

    ranked = await wrapper.search_scored_without_removed(
        "fixture", num_results=5, group_ids=["named"],
    )

    # With one lane down the scores of the first, complete search are better than half a fusion.
    expected = [("self", "Self", 2.0), ("live", "Live", 1.0)] if failed_lane is None else None
    assert ranked == expected


@pytest.mark.parametrize("dialect", [NEO4J, FALKOR])
def test_similar_count_admits_the_same_rows_as_entity_search(dialect: CypherDialect) -> None:
    count, search = (
        " ".join(query.split("RETURN n.uuid")[0].split())
        for query in (similar_count_admission_query(dialect), ENTITY_SEARCH_ADMISSION_QUERY)
    )
    assert count == search


@pytest.mark.asyncio
async def test_count_is_unavailable_if_the_final_read_cannot_verify() -> None:
    wrapper = _wrapper([_node("a")], [])
    wrapper.client.driver.execute_query.side_effect = RuntimeError("unavailable")
    assert await wrapper.count_similar_by_cosine("fixture", exclude_uuid="self", min_cosine=0.5) == -1


class _RecordingRepository:
    def __init__(self, *, mixed_dimensions: bool = False) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.mixed_dimensions = mixed_dimensions

    def execute(self, query: str, params: dict) -> list[dict]:
        self.calls.append((query, params))
        if self.mixed_dimensions and len(self.calls) == 1:
            raise RuntimeError("Vector dimension mismatch")
        if self.mixed_dimensions:
            return [{"_row_id": 1, "_embedding": [1.0, 0.0], "assertion_id": "complete", "valid_at": None}]
        return [{"assertion_id": "complete", "cosine": 1.0, "valid_at": None}]


@pytest.mark.parametrize("mode", ["indexed", "scan", "mixed"])
def test_assertion_visibility_is_in_every_candidate_query(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _RecordingRepository(mixed_dimensions=(mode == "mixed"))
    repo = MemoryQueryRepository(store)
    queries = store.calls
    if mode == "indexed":
        def capture(_spec, _var, where, tail, params, *_unused):
            return store.execute("WHERE " + " AND ".join(where) + tail, params)
        monkeypatch.setattr(repo, "_index_backed", capture)

    got = repo._search_assertion_embeddings_impl([1.0, 0.0], namespaces=["named"], native=(mode == "mixed"))
    assert [row["assertion_id"] for row in got] == ["complete"]
    candidate_queries = [call for call in queries if "$namespaces" in call[0]]
    assert len(candidate_queries) >= 1
    for query, params in candidate_queries:
        assert "coalesce(a.activation_pending, false) = false" in query
        # valid_at is no longer bounded in Cypher: future-dated facts are kept and labelled downstream.
        assert "a.valid_at <=" not in query and "datetime(" not in query
        assert "a.namespace IN $namespaces" in query and params["namespaces"] == ["named"]
        assert "subject_uuid: a.assertion_id" in query
        assert "subject_uuid: a.episode_uuid" in query
        assert "subject_uuid: a.subject_uuid" in query
        assert "_assertion_marker IS NULL AND _source_marker IS NULL AND _subject_marker IS NULL" in query
        # The namespace fence is a bounded post-read, never an inline label scan.
        assert "EvidenceNamespaceFence" not in query and "_ef" not in query
        assert "AS _fence_key" in query
        assert "assertion_read_now" not in params


class _AssertionStore:
    """Offline store: candidate rows carry a fence key; the fence read lists erasing keys."""

    def __init__(self, rows: list[dict], erasing: list[str], *, fail_fence: bool = False) -> None:
        self.rows, self.erasing, self.fail_fence = rows, erasing, fail_fence
        self.fence_reads: list[dict] = []

    def execute(self, query: str, params: dict) -> list[dict]:
        if "EvidenceNamespaceFence" in query:
            if self.fail_fence:
                raise RuntimeError("fence read down")
            self.fence_reads.append(params)
            assert "f.namespace_key IN $keys" in query and "erasing_ops" in query
            return [{"namespace_key": key} for key in self.erasing if key in params["keys"]]
        return [dict(row) for row in self.rows]


def _assertion_rows() -> list[dict]:
    return [
        {"assertion_id": "idle", "cosine": 0.9, "valid_at": None, "_fence_key": "idle-ns"},
        {"assertion_id": "future", "cosine": 0.8, "valid_at": "2999-01-01T00:00:00Z", "_fence_key": "idle-ns"},
        {"assertion_id": "bad", "cosine": 0.7, "valid_at": "not-a-date", "_fence_key": "idle-ns"},
        {"assertion_id": "erasing", "cosine": 0.6, "valid_at": "2020-01-01", "_fence_key": "erasing-ns"},
    ]


@pytest.mark.parametrize("mode", ["indexed", "scan"])
def test_assertion_search_drops_erasing_namespace_and_unparseable_valid_at(
    mode: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _AssertionStore(_assertion_rows(), ["erasing-ns"])
    repo = MemoryQueryRepository(store)
    if mode == "indexed":
        monkeypatch.setattr(repo, "_index_backed", lambda *a, **k: store.execute("candidate", {}))
    got = repo._search_assertion_embeddings_impl([1.0, 0.0], namespaces=None)
    # future and absent valid_at are returned; unparseable and in-flight-erasing namespace are not.
    assert [row["assertion_id"] for row in got] == ["idle", "future"]
    assert all("_fence_key" not in row for row in got)
    assert store.fence_reads == [{"keys": ["erasing-ns", "idle-ns"]}]


def test_assertion_search_skips_fence_read_without_rows_and_fails_closed() -> None:
    empty = _AssertionStore([], [])
    assert MemoryQueryRepository(empty)._search_assertion_embeddings_impl([1.0, 0.0]) == []
    assert empty.fence_reads == []
    broken = _AssertionStore(_assertion_rows(), [], fail_fence=True)
    with pytest.raises(RuntimeError, match="fence read down"):
        MemoryQueryRepository(broken)._search_assertion_embeddings_impl([1.0, 0.0])


def test_facet_world_time_does_not_use_belief_or_free_text_date() -> None:
    from menhir.infrastructure.facet_graph_reader import Neo4jFacetGraphReader

    seen = []
    class Graph:
        def execute(self, query, params, *, timeout_s=None):
            seen.append((query, params))
            return [
                {"uuid": "unknown", "namespace": "", "content": "module updated 2025-07-03",
                 "created_at": "2025-07-01", "files": ["src/a.py"]},
                {"uuid": "known", "namespace": "default", "valid_at": "2020-01-01",
                 "invalid_at": "2022-01-01", "expired_at": "2024-01-01"},
                {"uuid": "world-ended", "namespace": "default", "valid_at": "2020-01-01",
                 "invalid_at": "2022-01-01"},
                {"uuid": "future", "valid_at": "2999-01-01"},
                {"uuid": "bad", "valid_at": "not-a-date"},
            ]

    rows = Neo4jFacetGraphReader(Graph(), namespace="").fetch_facet_inputs(
        ["unknown", "known", "world-ended", "future", "bad"]
    )
    # future and absent valid_at are kept; an unparseable valid_at is not.
    assert set(rows) == {"unknown", "known", "world-ended", "future"}
    assert rows["unknown"].namespace == "default"
    facets = rows["unknown"].to_memory("unknown").facets
    assert facets.valid_time is None and facets.file == {"src/a.py"}
    assert rows["known"].valid_time == "2020-01-01"
    assert rows["known"].invalid_at == "2022-01-01" and rows["known"].expired_at == "2024-01-01"
    assert rows["known"].belief_bucket == "historical"
    assert rows["world-ended"].belief_bucket is None
    query, params = seen[0]
    assert "coalesce(n.namespace, n.group_id) AS namespace" in query
    assert "ErasureMarker" in query and "erasing_ops" in query and "rederive_pending" in query
    assert params["tenant_namespaces"] == ["default", ""]


@pytest.mark.parametrize(("namespace", "stored_scopes"), [(None, None), ("", ["default", ""]), ("team", ["team"])])
def test_file_discovery_binds_verified_request_scope(namespace, stored_scopes) -> None:
    from menhir.infrastructure.structural_anchoring import find_cross_linked_semantic_entities

    store = SimpleNamespace(execute=lambda query, params: seen.append((query, params)) or [{"uuid": "verified"}])
    seen = []
    assert find_cross_linked_semantic_entities(store, ["anchor"], namespace=namespace) == ["verified"]
    query, params = seen[0]
    assert params == {"struct_uuids": ["anchor"], "tenant_namespaces": stored_scopes}
    assert "sem.namespace IS NOT NULL OR sem.group_id IS NOT NULL" in query
