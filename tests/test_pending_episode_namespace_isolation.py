"""Pending-recall ownership contracts and live engine parity."""

from __future__ import annotations

import uuid as uuidlib
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from menhir.domain.namespace import (
    EPISODE_RECALL_NAMESPACE_FIELD,
    tenant_scope_cypher,
    tenant_scope_prefilter_cypher,
)
from menhir.services.recall_support_pending import RecallPendingMixin
from menhir.infrastructure.episode_lifecycle import EpisodeLifecycleRepository


class _RecordingNeo4j:
    """Stand-in for the neo4j driver: records queries/params and simulates the WHERE."""

    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = list(rows)
        self.executed_queries: list[str] = []
        self.executed_params: list[dict[str, object]] = []

    def execute(self, query: str, *, params: dict[str, object]) -> list[dict[str, object]]:
        self.executed_queries.append(query)
        self.executed_params.append(params)
        tokens = [str(t).lower() for t in params.get("tokens") or []]
        # The shared tenancy predicate binds the accepted spellings (None = unscoped).
        tenant_namespaces = params.get("tenant_namespaces")
        out: list[dict[str, object]] = []
        for row in self.rows:
            if str(row.get("processing_state") or "") not in {"PENDING", "ENRICHING"}:
                continue
            owner = row.get("namespace")
            if owner is None:
                owner = row.get("group_id")
            if tenant_namespaces is not None and owner not in tenant_namespaces:
                continue
            content = str(row.get("content") or "").lower()
            name = str(row.get("name") or "").lower()
            if not any(token in content or token in name for token in tokens):
                continue
            stamp = row.get("namespace")
            out.append({
                **row,
                "namespace": "default" if stamp is None else stamp,
                EPISODE_RECALL_NAMESPACE_FIELD: owner,
            })
        return out[:int(params["limit"])]


def _pending_episode(uuid: str, namespace: str | None, content: str) -> dict[str, object]:
    return {
        "uuid": uuid,
        "name": f"{uuid} memory",
        "content": content,
        "namespace": namespace,
        "scope": "SESSION",
        "type": "EPISODIC",
        "processing_state": "PENDING",
    }


def test_pending_episode_fetch_isolates_foreign_namespace() -> None:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = _RecordingNeo4j(
        [_pending_episode("ep-a", "tenant-a", "ZEPHYR launch planned")]
    )
    token = "zephyr"

    tenant_b_rows = repo.fetch_relevant_pending_episodes(token, namespace="tenant-b")
    assert tenant_b_rows == []

    tenant_a_rows = repo.fetch_relevant_pending_episodes(token, namespace="tenant-a")
    assert [r["uuid"] for r in tenant_a_rows] == ["ep-a"]

    cypher = repo.neo4j.executed_queries[-1]
    assert tenant_scope_cypher("n") in cypher
    assert repo.neo4j.executed_params[-1]["tenant_namespaces"] == ["tenant-a"]


def test_pending_episode_fetch_omitted_namespace_preserves_global_behavior() -> None:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = _RecordingNeo4j(
        [
            _pending_episode("ep-a", "tenant-a", "ZEPHYR launch planned"),
            _pending_episode("ep-b", "tenant-b", "zephyr unrelated"),
        ]
    )

    rows = repo.fetch_relevant_pending_episodes("zephyr")

    assert {r["uuid"] for r in rows} == {"ep-a", "ep-b"}
    assert repo.neo4j.executed_params[-1]["tenant_namespaces"] is None


@pytest.mark.parametrize("scope", ["", "default", "  ", "  default  "])
def test_pending_default_scope_uses_verified_membership_before_limit(scope: str) -> None:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = _RecordingNeo4j([
        _pending_episode("unknown", None, "zephyr"),
        {**_pending_episode("named", "Team", "zephyr"), "group_id": ""},
        {**_pending_episode("group-only", None, "zephyr"), "group_id": ""},
        _pending_episode("alias", "default", "zephyr"),
        _pending_episode("blank", "", "zephyr"),
    ])

    selected = repo.fetch_relevant_pending_episodes("zephyr", namespace=scope, limit=3)
    assert [(row["uuid"], row[EPISODE_RECALL_NAMESPACE_FIELD]) for row in selected] == [
        ("group-only", ""), ("alias", "default"), ("blank", ""),
    ]
    query = repo.neo4j.executed_queries[-1]
    assert query.index(tenant_scope_prefilter_cypher("n")) < query.index("LIMIT")
    assert query.index(tenant_scope_cypher("n")) < query.index("LIMIT")

    # Omission still selects the unowned row, without turning its display
    # namespace into ownership evidence. Named matching stays case-sensitive.
    selected = repo.fetch_relevant_pending_episodes("zephyr", limit=1)
    assert [(row["uuid"], row["namespace"], row[EPISODE_RECALL_NAMESPACE_FIELD]) for row in selected] == [
        ("unknown", "default", None),
    ]
    assert tenant_scope_prefilter_cypher("n") not in repo.neo4j.executed_queries[-1]
    assert [r["uuid"] for r in repo.fetch_relevant_pending_episodes(
        "zephyr", namespace="Team",
    )] == ["named"]
    assert repo.fetch_relevant_pending_episodes("zephyr", namespace="team") == []


_MISSING_OWNER = object()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["wait", "refresh"])
@pytest.mark.parametrize("state", ["PENDING", "READY"])
@pytest.mark.parametrize(("request_scope", "initial", "updated", "keep"), [
    ("", "default", "", True),
    ("default", "", "default", True),
    ("Team", "Team", "Team", True),
    ("Team", "Team", "team", False),
    ("", "default", None, False),
    ("", "default", _MISSING_OWNER, False),
    ("", "default", "Team", False),
    (None, None, _MISSING_OWNER, True),
])
async def test_pending_scope_is_rechecked_after_each_status_read(
    path: str, state: str, request_scope: str | None, initial: str | None,
    updated: object, keep: bool,
) -> None:
    support = RecallPendingMixin()
    wait_calls: list[str] = []
    refresh_calls: list[str] = []
    query_scopes: list[str | None] = []
    requested_links: list[str] = []

    row = {
        "uuid": "episode", "scope": "SESSION", "session_id": "s", "namespace": initial,
        EPISODE_RECALL_NAMESPACE_FIELD: initial, "processing_state": "PENDING",
    }
    refreshed = {
        **row, "processing_state": state, "resolved_episode_uuid": "resolved",
        "_episode_recall_visible": True, "linked_entity_uuids": ["inline"],
    }
    if updated is _MISSING_OWNER:
        refreshed.pop(EPISODE_RECALL_NAMESPACE_FIELD)
    else:
        refreshed[EPISODE_RECALL_NAMESPACE_FIELD] = updated

    def candidates(*args, namespace, **kwargs):
        query_scopes.append(namespace)
        # Defensive service filtering must occur before the wait, even on a bad
        # response. For global scope this row belongs to another session anyway.
        wrong = {**row, "uuid": "other-session", "session_id": "t"}
        if request_scope is not None:
            wrong = {**row, "uuid": "unowned"}
            wrong.pop(EPISODE_RECALL_NAMESPACE_FIELD)
        return [wrong, row]

    async def wait(uuid, *, timeout_s):
        wait_calls.append(uuid)
        return refreshed

    def refresh(uuid):
        refresh_calls.append(uuid)
        return refreshed

    def links(ids):
        requested_links.extend(ids)
        return {"resolved": ["linked"]}

    support.graph_adapter = SimpleNamespace(
        fetch_relevant_pending_episodes=candidates,
        fetch_episode_processing=refresh,
        fetch_linked_entity_uuids_for_episodes=links,
    )
    support.ingest_service = SimpleNamespace(wait_for_episode_processing=wait)
    pending, entities = await support._wait_for_pending_episodes(
        "zephyr", limit=3, timeout_s=0.0 if path == "refresh" else 1.0,
        namespace=request_scope, session_id="s",
    )
    assert query_scopes == ["default" if request_scope == "" else request_scope]
    assert wait_calls == (["episode"] if path == "wait" else [])
    assert refresh_calls == (["episode"] if path == "refresh" else [])
    assert [r["uuid"] for r in pending] == (["episode"] if keep and state == "PENDING" else [])
    assert requested_links == (["resolved"] if keep and state == "READY" else [])
    assert entities == (["inline", "linked"] if keep and state == "READY" else [])


@pytest.fixture(params=["neo4j", "falkor"])
def pending_scope_store(request, tmp_path):
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        from menhir.infrastructure.falkor import FalkorLiteRepository

        with FalkorLiteRepository(tmp_path / "pending-scope.rdb") as repo:
            yield repo


@pytest.mark.online
@pytest.mark.asyncio
async def test_explicit_pending_filters_ownership_before_limit_on_each_engine(
    pending_scope_store, stub_graphiti_client,
) -> None:
    from menhir.infrastructure.graph_backend import build_graph_backend
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

    from menhir.services.ingest_intake import IngestIntakeMixin
    from menhir.services.recall_service import RecallService
    from menhir.services.scoring_service import ScoringService

    store = pending_scope_store
    key = f"scopeproof{uuidlib.uuid4().hex}"
    native = build_graph_backend(store).dialect.native
    instant = "$time" if native else "datetime($time)"
    seeds = [
        ("unknown", None, None), ("cross", "Team", ""), ("group-only", None, ""),
        ("alias", "default", ""), ("blank", "", ""), ("named-group", None, "Team"),
        ("padded", " default ", ""), ("case-other", "team", "Team"),
    ]
    try:
        for i, (case, namespace, group_id) in enumerate(seeds, 1):
            store.execute(
                "CREATE (n:Episodic {uuid:$uuid, test_tag:$test, content:$test, "
                "scope:'PERSISTENT', processing_state:'PENDING', namespace:$ns, "
                f"group_id:$group, created_at:{instant}}})",
                {"uuid": f"{key}-{case}", "test": key, "ns": namespace,
                 "group": group_id, "time": f"2026-12-{i:02d}T00:00:00+00:00"},
            )
        adapter = MemoryGraphAdapter(neo4j=store)
        for scope in ("", "default", "   ", "  default  "):
            rows = adapter.fetch_relevant_pending_episodes(key, limit=3, namespace=scope)
            assert [
                (r["uuid"].removeprefix(f"{key}-"), r[EPISODE_RECALL_NAMESPACE_FIELD]) for r in rows
            ] == [
                ("group-only", ""), ("alias", "default"), ("blank", ""),
            ]
        for scope, expected in [(None, ["unknown"]), ("Team", ["cross"]), ("team", ["case-other"])]:
            rows = adapter.fetch_relevant_pending_episodes(key, limit=1, namespace=scope)
            assert [r["uuid"].removeprefix(f"{key}-") for r in rows] == expected
            if scope is None:
                assert rows[0]["namespace"] == "default"
                assert rows[0][EPISODE_RECALL_NAMESPACE_FIELD] is None
        assert [r["uuid"].removeprefix(f"{key}-") for r in adapter.fetch_relevant_pending_episodes(
            key, limit=3, namespace="Team",
        )] == ["cross", "named-group"]
        for case, owner in (("unknown", None), ("group-only", ""), ("alias", "default"),
                            ("named-group", "Team"), ("cross", "Team")):
            status = adapter.fetch_episode_processing(f"{key}-{case}")
            assert status is not None and status[EPISODE_RECALL_NAMESPACE_FIELD] == owner

        ingest = IngestIntakeMixin()
        ingest.graph_adapter = adapter
        stub_graphiti_client.search_scored_results = []
        service = RecallService(
            graphiti_client=stub_graphiti_client, graph_adapter=adapter, scoring_service=ScoringService(),
            ingest_service=ingest,
        )
        for scope, expected in [
            ("", ["group-only", "alias", "blank"]), ("default", ["group-only", "alias", "blank"]),
            ("Team", ["cross", "named-group"]), (None, ["unknown", "cross", "group-only"]),
        ]:
            result = await service.recall(
                key, namespace=scope, limit=3, wait_for_pending=True, pending_wait_timeout_s=0.1,
            )
            assert [row.uuid.removeprefix(f"{key}-") for row in result.results] == expected
            assert all(row.memory_type == "EPISODIC_PENDING" for row in result.results)
            assert all(EPISODE_RECALL_NAMESPACE_FIELD not in row for row in asdict(result)["results"])
    finally:
        store.execute("MATCH (n {test_tag:$tag}) DETACH DELETE n", {"tag": key})


@pytest.mark.online
@pytest.mark.asyncio
async def test_pending_query_filters_session_before_limit_and_flows_through_recall(
    test_neo4j_repo, stub_graphiti_client,
) -> None:
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
    from menhir.services.recall_service import RecallService
    from menhir.services.scoring_service import ScoringService

    ns = f"test-pending-session-{uuidlib.uuid4()}"
    rows = [
        {"uuid": f"{ns}-{name}", "scope": scope, "session_id": owner,
         "namespace": namespace, "sequence": index}
        for index, (name, scope, owner, namespace) in enumerate([
            ("foreign-1", "SESSION", "B", ns), ("foreign-2", "SESSION", "B", ns),
            ("foreign-3", "SESSION", "B", ns), ("ownerless", "SESSION", None, ns),
            ("blank-scope", "", "B", ns), ("missing-scope", None, "B", ns),
            ("own", "SESSION", "A", ns), ("durable", "PERSISTENT", "B", ns),
            ("legacy-own", None, "A", ns),
            ("other-tenant", "SESSION", "A", f"{ns}-other"),
        ])
    ]
    test_neo4j_repo.execute(
        "UNWIND $rows AS row CREATE (n:Episodic) SET n = row, n.test_tag=$tag, "
        "n.content='zephyr pending fact', n.processing_state='PENDING', "
        "n.created_at=datetime('2026-01-01') + duration({seconds:row.sequence})",
        params={"rows": rows, "tag": ns},
    )
    try:
        adapter = MemoryGraphAdapter(neo4j=test_neo4j_repo)
        selected = adapter.fetch_relevant_pending_episodes(
            "zephyr", limit=3, namespace=ns, include_session=True, session_id="A",
        )
        expected = {f"{ns}-own", f"{ns}-durable", f"{ns}-legacy-own"}
        assert {row["uuid"] for row in selected} == expected
        assert next(row for row in selected if row["scope"] == "SESSION")["session_id"] == "A"
        durable = adapter.fetch_relevant_pending_episodes(
            "zephyr", namespace=ns, include_session=False, session_id="A",
        )
        assert [row["uuid"] for row in durable] == [f"{ns}-durable"]
        assert len(adapter.fetch_relevant_pending_episodes("zephyr", namespace=ns)) == 3
        assert adapter.fetch_relevant_pending_episodes("zephyr", namespace=f"{ns}-missing") == []

        async def wait(episode_uuid, *, timeout_s):
            return adapter.fetch_episode_processing(episode_uuid)

        stub_graphiti_client.search_scored_results = []
        svc = RecallService(
            graphiti_client=stub_graphiti_client, graph_adapter=adapter,
            scoring_service=ScoringService(), ingest_service=SimpleNamespace(wait_for_episode_processing=wait),
        )
        result = await svc.recall(
            "zephyr", namespace=ns, include_session=True, session_id="A",
            wait_for_pending=True, pending_wait_timeout_s=0.01,
        )
        assert {row.uuid for row in result.results} == expected
        result = await svc.recall(
            "zephyr", namespace=ns, include_session=False, session_id="A",
            wait_for_pending=True, pending_wait_timeout_s=0.01,
        )
        assert [row.uuid for row in result.results] == [f"{ns}-durable"]
    finally:
        test_neo4j_repo.execute("MATCH (n {test_tag:$tag}) DETACH DELETE n", params={"tag": ns})
