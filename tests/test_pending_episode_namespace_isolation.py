"""Pending-recall ownership contracts and live engine parity."""

from __future__ import annotations

import uuid as uuidlib

import pytest

from menhir.domain.episode_nodes import menhir_queue_episode_cypher
from menhir.domain.namespace import (
    EPISODE_RECALL_NAMESPACE_FIELD,
    tenant_scope_cypher,
    tenant_scope_prefilter_cypher,
)
from menhir.domain.structural_memory import non_structural_memory_cypher
from menhir.domain.verbatim_skip_status import verbatim_skipped_cypher
from menhir.infrastructure.cypher import EPISODE_NOT_ERASED
from menhir.infrastructure.episode_lifecycle import EpisodeLifecycleRepository
from menhir.infrastructure.erasure_fence_cypher import EPISODE_ERASURE_CLEAR


class _RecordingNeo4j:
    """Stand-in for the neo4j driver: records queries/params and simulates the WHERE."""

    def __init__(self, rows: list[dict[str, object]]) -> None:
        self.rows = list(rows)
        self.executed_queries: list[str] = []
        self.executed_params: list[dict[str, object]] = []

    def execute(self, query: str, *, params: dict[str, object]) -> list[dict[str, object]]:
        self.executed_queries.append(query)
        self.executed_params.append(params)
        tenant_namespaces = params.get("tenant_namespaces")
        include_session = bool(params.get("include_session"))
        session_id = params.get("session_id")
        waiting = {"PENDING", "ENRICHING"}
        waiting_uuids = {
            row["uuid"] for row in self.rows if str(row.get("processing_state") or "") in waiting
        }
        skipped_clients_query = "extraction_skipped_for" in query
        count = 0
        for row in self.rows:
            if row.get("is_evidence_projection"):  # non_structural_memory_cypher
                continue
            if skipped_clients_query:
                if not (
                    row.get("processing_state") == "READY"
                    and row.get("processing_substage") == "verbatim_skipped"
                    and row.get("extraction_skipped_for") in waiting_uuids
                ):
                    continue
            elif str(row.get("processing_state") or "") not in waiting:
                continue
            namespace = row.get("namespace")
            group_id = row.get("group_id")
            if tenant_namespaces is not None:
                if namespace not in tenant_namespaces and group_id not in tenant_namespaces:
                    continue
                owner = namespace if namespace is not None else group_id
                silo = "" if owner is None else owner
                if silo not in tenant_namespaces:
                    continue
            scope = row.get("scope")
            scope_text = "" if scope is None else str(scope)
            identifiable = scope_text != "" and scope_text != "SESSION"
            if not identifiable and not (
                include_session
                and (session_id is None or str(row.get("session_id") or "") == session_id)
            ):
                continue
            count += 1
        return [{"pending_count": count}]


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


def test_pending_episode_count_isolates_foreign_namespace() -> None:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = _RecordingNeo4j(
        [_pending_episode("ep-a", "tenant-a", "ZEPHYR launch planned")]
    )

    assert repo.count_waiting_episodes(namespace="tenant-b") == 0
    assert repo.count_waiting_episodes(namespace="tenant-a") == 1

    cypher = repo.neo4j.executed_queries[-1]
    assert tenant_scope_cypher("n") in cypher
    assert repo.neo4j.executed_params[-1]["tenant_namespaces"] == ["tenant-a"]


def test_pending_episode_count_omitted_namespace_preserves_global_behavior() -> None:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = _RecordingNeo4j(
        [
            _pending_episode("ep-a", "tenant-a", "ZEPHYR launch planned"),
            _pending_episode("ep-b", "tenant-b", "zephyr unrelated"),
        ]
    )

    assert repo.count_waiting_episodes() == 2
    assert repo.neo4j.executed_params[-1]["tenant_namespaces"] is None


@pytest.mark.parametrize("scope", ["", "default", "  ", "  default  "])
def test_pending_default_scope_count_uses_verified_membership(scope: str) -> None:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = _RecordingNeo4j([
        _pending_episode("unknown", None, "zephyr"),
        {**_pending_episode("named", "Team", "zephyr"), "group_id": ""},
        {**_pending_episode("group-only", None, "zephyr"), "group_id": ""},
        _pending_episode("alias", "default", "zephyr"),
        _pending_episode("blank", "", "zephyr"),
    ])

    assert repo.count_waiting_episodes(namespace=scope) == 3
    query = repo.neo4j.executed_queries[-1]
    assert tenant_scope_prefilter_cypher("n") in query
    assert tenant_scope_cypher("n") in query

    # Omission still counts the unowned row, without turning its display
    # namespace into ownership evidence. Named matching stays case-sensitive.
    assert repo.count_waiting_episodes() == 5
    assert tenant_scope_prefilter_cypher("n") not in repo.neo4j.executed_queries[-1]
    assert repo.count_waiting_episodes(namespace="Team") == 1
    assert repo.count_waiting_episodes(namespace="team") == 0


def _projection(uuid: str, namespace: str, state: str) -> dict[str, object]:
    return {
        **_pending_episode(uuid, namespace, "projection"),
        "processing_state": state, "scope": "PERSISTENT", "is_evidence_projection": True,
    }


def _skipped_client(uuid: str, namespace: str, projection: str, **extra: object) -> dict[str, object]:
    return {
        **_pending_episode(uuid, namespace, "skipped"),
        "processing_state": "READY",
        "processing_substage": "verbatim_skipped",
        "extraction_skipped_for": projection,
        **extra,
    }


def test_waiting_count_adds_verbatim_skipped_clients_of_waiting_projections() -> None:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = _RecordingNeo4j([
        _pending_episode("raw", "tenant-a", "raw waiting"),
        _projection("proj", "tenant-a", "ENRICHING"),
        _skipped_client("client", "tenant-a", "proj"),
        _skipped_client("client-other-ns", "tenant-b", "proj"),
        _skipped_client("client-failed-proj", "tenant-a", "failed-proj"),
        _projection("failed-proj", "tenant-a", "FAILED"),
    ])

    # raw + the one skipped client; projections and the FAILED projection's client are not counted
    assert repo.count_waiting_episodes(namespace="tenant-a") == 2
    first, second = repo.neo4j.executed_queries[-2:]
    assert "extraction_skipped_for" not in first
    assert "p.extraction_skipped_for" not in second
    assert "n.extraction_skipped_for = p.uuid" in second
    assert verbatim_skipped_cypher("n") in second
    assert second.index("(p:Episodic)") < second.index("(n:Episodic)")
    # Every client filter except the entry test is shared by both queries.
    for fragment in (
        tenant_scope_prefilter_cypher("n"), tenant_scope_cypher("n"), menhir_queue_episode_cypher("n"),
        EPISODE_NOT_ERASED, EPISODE_ERASURE_CLEAR, "<> 'CANDIDATE'", "<> 'GONE'",
        non_structural_memory_cypher("n"), "$include_session",
    ):
        assert fragment in first and fragment in second, fragment
    assert repo.neo4j.executed_params[-1] == repo.neo4j.executed_params[-2]


def test_waiting_count_session_rule_applies_to_skipped_clients() -> None:
    repo = EpisodeLifecycleRepository()
    repo.neo4j = _RecordingNeo4j([
        _projection("proj", "tenant-a", "PENDING"),
        _skipped_client("mine", "tenant-a", "proj", session_id="A"),
        _skipped_client("theirs", "tenant-a", "proj", session_id="B"),
    ])

    assert repo.count_waiting_episodes(namespace="tenant-a", session_id="A") == 1
    assert repo.count_waiting_episodes(namespace="tenant-a", include_session=False) == 0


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
async def test_explicit_pending_counts_filter_ownership_on_each_engine(
    pending_scope_store,
) -> None:
    from menhir.infrastructure.graph_backend import build_graph_backend
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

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
            assert adapter.count_waiting_episodes(namespace=scope) == 3
        for scope, expected in [(None, 8), ("Team", 2), ("team", 1)]:
            assert adapter.count_waiting_episodes(namespace=scope) == expected
        assert adapter.count_waiting_episodes(namespace="Team") == 2
        for case, owner in (("unknown", None), ("group-only", ""), ("alias", "default"),
                            ("named-group", "Team"), ("cross", "Team")):
            status = adapter.fetch_episode_processing(f"{key}-{case}")
            assert status is not None and status[EPISODE_RECALL_NAMESPACE_FIELD] == owner
    finally:
        store.execute("MATCH (n {test_tag:$tag}) DETACH DELETE n", {"tag": key})


@pytest.mark.online
@pytest.mark.asyncio
async def test_pending_counts_filter_session_ownership(
    test_neo4j_repo,
) -> None:
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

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
        assert adapter.count_waiting_episodes(
            namespace=ns, include_session=True, session_id="A",
        ) == 3
        assert adapter.count_waiting_episodes(
            namespace=ns, include_session=False, session_id="A",
        ) == 1
        assert adapter.count_waiting_episodes(namespace=ns) == 9
        assert adapter.count_waiting_episodes(namespace=f"{ns}-missing") == 0
    finally:
        test_neo4j_repo.execute("MATCH (n {test_tag:$tag}) DETACH DELETE n", params={"tag": ns})
