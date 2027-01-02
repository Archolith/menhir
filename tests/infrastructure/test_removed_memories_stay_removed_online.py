"""Online (live Neo4j and embedded FalkorDB) tests for memories ``resolve_conflict`` removed.

Run only with --run-online. Before #1975 consolidation promoted a removed SESSION memory back to
PERSISTENT/ACTIVE. Before #1976 the next similar memory was grouped with the removed one, which hid
the live memory from recall, and the suggested resolution then removed it too.
"""

# ruff: noqa: F811

from __future__ import annotations

import threading
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from menhir.config import MemorySettings
from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.services.lifecycle_service import LifecycleService
from tests.test_erase_blanks_view_text_online import (  # noqa: F401 - fixtures
    engine,
    store,
)

pytestmark = pytest.mark.online


class _Case:
    """One namespace of memories on one engine."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self.adapter = MemoryGraphAdapter(neo4j=store)
        self.tag = uuid4().hex[:8]
        self.ns = f"removed-{self.tag}"
        self.gid = f"g-{self.tag}"

    def seed(self, name: str, **props: Any) -> str:
        uuid = f"{name}-{self.tag}"
        base = {
            "uuid": uuid, "name": name, "summary": f"{name} summary", "namespace": self.ns,
            "group_id": self.ns, "scope": "PERSISTENT", "freshness": "ACTIVE", "type": "SEMANTIC",
        }
        stored = {key: value for key, value in {**base, **props}.items() if value is not None}
        self.store.execute("CREATE (n:Entity) SET n = $p", params={"p": stored})
        return uuid

    def seed_session(self, name: str) -> str:
        """An enriched memory, flagged so that consolidation promotes it without a search."""
        return self.seed(
            name, scope="SESSION", freshness=None, session_id=self.tag, user_flagged=True
        )

    def seed_member(self, name: str, status: str = "unresolved", **props: Any) -> str:
        return self.seed(name, conflict_group_id=self.gid, conflict_status=status, **props)

    def nodes(self) -> dict[str, dict[str, Any]]:
        rows = self.store.execute(
            "MATCH (n:Entity {namespace: $ns}) RETURN n.uuid AS uuid, properties(n) AS p",
            params={"ns": self.ns},
        )
        return {row["uuid"]: dict(row["p"]) for row in rows}

    def group_of(self, uuid: str) -> str | None:
        return self.nodes()[uuid].get("conflict_group_id")

    def resolve(self, action: str = "replace", **kw: Any) -> dict[str, Any]:
        return self.adapter.resolve_conflict_group(self.gid, action, namespace=self.ns, **kw)

    def remove(self, keep: str, gone: str, action: str = "replace") -> None:
        """Group two memories and resolve the group, as an operator does."""
        assert self.adapter.set_conflict(keep, gone, self.gid) == (self.gid, 2)
        assert self.resolve(action, keep_uuid=keep)["removed_uuids"] == [gone]

    def search_client(self, hits: list[str]) -> GraphitiClient:
        """Graphiti returns ``hits`` in rank order; the admission read runs on the real store."""

        async def execute_query(query: str, **params: Any) -> tuple[list[dict], None, None]:
            return self.store.execute(query, params=params), None, None

        nodes = [SimpleNamespace(uuid=uuid, name="hit", labels=["Entity"]) for uuid in hits]
        return GraphitiClient(client=SimpleNamespace(
            driver=SimpleNamespace(execute_query=execute_query),
            search_=AsyncMock(return_value=SimpleNamespace(
                nodes=nodes, node_reranker_scores=[0.9] * len(nodes),
            )),
        ))

    def service(self, hits: list[str] | None = None, *, llm: bool = True) -> LifecycleService:
        model = MagicMock()
        model.confirm_contradiction = AsyncMock(side_effect=AssertionError("nothing to review"))
        return LifecycleService(
            graph_adapter=self.adapter, graphiti_client=self.search_client(hits or []),
            llm=model if llm else None, settings=MemorySettings(),
        )

    async def found(self, *hits: str) -> list[str]:
        """What the search behind recall returns for these hits."""
        rows = await self.search_client(list(hits)).search_scored("hit", group_ids=[self.ns])
        return [row[0] for row in rows]


@pytest.fixture
def case(store: Any) -> Iterator[_Case]:
    made = _Case(store)
    yield made
    store.execute("MATCH (n:Entity {namespace: $ns}) DETACH DELETE n", params={"ns": made.ns})
    store.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) DETACH DELETE f",
        params={"ns": made.ns},
    )


@pytest.mark.parametrize("action", ["replace", "discard_new"])
async def test_consolidation_leaves_a_removed_session_memory_removed(
    case: _Case, action: str
) -> None:
    """#1975. Fails on base: both are promoted, and the removed one is ACTIVE again."""
    kept, removed = case.seed_session("kept"), case.seed_session("removed")
    case.remove(kept, removed, action)

    fetched = case.adapter.fetch_session_entities(session_id=case.tag)
    result = await case.service().consolidate_session(case.tag)

    assert [row["uuid"] for row in fetched] == [kept]
    assert result.promoted == 1
    nodes = case.nodes()
    assert (nodes[kept]["scope"], nodes[kept]["freshness"]) == ("PERSISTENT", "ACTIVE")
    assert (nodes[removed]["scope"], nodes[removed]["freshness"]) == ("SESSION", "GONE")
    assert await case.found(removed, kept) == [kept]


def test_a_memory_removed_after_the_fetch_is_not_promoted(case: _Case) -> None:
    """#1975: the promotion write checks again, so a resolve in between wins."""
    kept, removed = case.seed_session("kept"), case.seed_session("removed")
    fetched = [row["uuid"] for row in case.adapter.fetch_session_entities(session_id=case.tag)]
    assert sorted(fetched) == sorted([kept, removed])
    case.remove(kept, removed)

    assert case.adapter.promote_to_persistent(fetched) == [kept]
    assert case.nodes()[removed]["freshness"] == "GONE"


def test_a_promotion_waiting_on_a_resolve_does_not_undo_it(test_neo4j_repo: Any) -> None:
    """#1975, Neo4j only: a WHERE is not checked again after the write waited for the node lock."""
    case = _Case(test_neo4j_repo)
    removed = case.seed_session("removed")
    promoted: list[list[str]] = []
    worker = threading.Thread(
        target=lambda: promoted.append(case.adapter.promote_to_persistent([removed]))
    )
    try:
        with test_neo4j_repo._get_driver().session(database=test_neo4j_repo.database) as session:
            tx = session.begin_transaction()
            tx.run("MATCH (n:Entity {uuid: $u}) SET n.freshness = 'GONE'", u=removed).consume()
            worker.start()
            worker.join(timeout=1.0)
            waited = worker.is_alive()
            tx.commit()
        worker.join(timeout=30)

        assert waited, "the promotion did not wait for the node lock"
        assert promoted == [[]]
        node = case.nodes()[removed]
        assert (node["scope"], node["freshness"]) == ("SESSION", "GONE")
    finally:
        test_neo4j_repo.execute(
            "MATCH (n:Entity {namespace: $ns}) DETACH DELETE n", params={"ns": case.ns}
        )


@pytest.mark.parametrize("removed_first", [True, False])
def test_a_removed_memory_cannot_join_a_group(case: _Case, removed_first: bool) -> None:
    """#1976. Fails on base: both nodes get the group id."""
    pair = [case.seed("removed", freshness="GONE"), case.seed("live")]
    before = case.nodes()

    _, updated = case.adapter.set_conflict(
        *(pair if removed_first else reversed(pair)), new_group_id=case.gid
    )

    assert updated == 0
    assert case.nodes() == before


async def test_the_next_similar_memory_is_compared_with_a_live_one(case: _Case) -> None:
    """#1976. The removed memory ranks first. Fails on base: the new one is paired with it, and the
    scan never reaches the live memory it does contradict."""
    kept, removed = case.seed("kept"), case.seed("removed")
    case.remove(kept, removed)
    new = case.seed("new")
    row = {"uuid": new, "name": "new", "content": "", "namespace": case.ns}

    alone = await case.service([removed])._check_contradictions_batch([row], since={})
    assert alone == 0 and case.group_of(new) is None

    found = await case.service([removed, kept])._check_contradictions_batch([row], since={})
    assert found == 1
    assert case.group_of(new) is not None and case.group_of(new) == case.group_of(kept)
    assert case.group_of(removed) is None


async def test_a_removed_memory_does_not_outrank_the_live_contradiction(
    case: _Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1976 with the scores a real search gives: third place scores 0.67, below the conflict band."""
    from graphiti_core.search import search_utils

    kept, removed = case.seed("kept"), case.seed("removed")
    case.remove(kept, removed)
    new = case.seed("new")
    service = case.service([new, removed, kept], llm=False)
    client = service.graphiti_client
    found = client.client.search_.return_value
    found.node_reranker_scores = [2.0, 1.0, 2 / 3]
    for lane in ("node_fulltext_search", "node_similarity_search"):
        monkeypatch.setattr(search_utils, lane, AsyncMock(return_value=found.nodes))
    monkeypatch.setattr(client, "embed_query", AsyncMock(return_value=[0.1]))

    row = {"uuid": new, "name": "new", "content": "", "namespace": case.ns}
    assert await service._check_contradictions_batch([row], since={}) == 1

    assert case.group_of(new) is not None and case.group_of(new) == case.group_of(kept)
    assert case.group_of(removed) is None


@pytest.mark.parametrize("status", ["pending_llm_review", "unresolved"])
async def test_review_frees_a_live_memory_grouped_with_a_removed_one(
    case: _Case, status: str
) -> None:
    """A group stored before #1976: the live memory leaves it without a model call."""
    live = case.seed_member("live", status)
    removed = case.seed_member("removed", status, freshness="GONE")
    listed = case.adapter.list_conflict_groups(
        status=status, namespace=case.ns, include_all_members=True
    )
    plain = case.adapter.list_conflict_groups(status=status, namespace=case.ns)

    result = await case.service().confirm_pending_conflicts(status=status, namespace=case.ns)

    for groups in (listed, plain):
        assert [[m["uuid"] for m in group["members"]] for group in groups] == [[live]]
    assert result["cleared"] == 1
    nodes = case.nodes()
    assert nodes[live].get("conflict_group_id") is None
    assert nodes[live]["conflict_status"] == "false_positive"
    assert nodes[live]["freshness"] == "ACTIVE"
    assert nodes[removed]["freshness"] == "GONE"


@pytest.mark.parametrize("action", ["replace", "discard_new"])
@pytest.mark.parametrize("named", ["keep_uuid", "remove_uuid"])
def test_a_removed_member_cannot_be_kept_or_removed_again(
    case: _Case, action: str, named: str
) -> None:
    """#1976. Fails on base: keeping the removed one removes the live one, so both are lost."""
    live, removed = case.seed_member("live"), case.seed_member("removed", freshness="GONE")
    before = case.nodes()
    chosen = {"keep_uuid": live, named: removed}

    with pytest.raises(ValueError, match=f"{named} .* was already removed"):
        case.resolve(action, **chosen)

    assert case.nodes() == before


def test_replace_without_a_target_leaves_a_removed_member_alone(case: _Case) -> None:
    """What the listing shows is what is removed; the removed text is not absorbed."""
    live = case.seed_member("live", content="live text")
    other = case.seed_member("other", content="other text")
    removed = case.seed_member("removed", content="withdrawn text", freshness="GONE")

    result = case.resolve(keep_uuid=live)

    assert result["removed_uuids"] == [other]
    nodes = case.nodes()
    assert "other text" in nodes[live]["content"]
    assert "withdrawn text" not in nodes[live]["content"]
    assert nodes[live]["absorbed_from"] == [other]
    assert all(nodes[uuid].get("conflict_group_id") is None for uuid in (live, other, removed))
    assert nodes[removed]["freshness"] == "GONE"


def test_a_removed_member_does_not_count_in_group_state(case: _Case) -> None:
    """A pending removed member neither blocks ageing out nor goes back to review."""
    live = [case.seed_member("one"), case.seed_member("two")]
    removed = case.seed_member("removed", "resolved", freshness="GONE")

    assert case.adapter.requeue_conflicts_for_llm_review(namespace=case.ns) == 1
    assert case.nodes()[removed]["conflict_status"] == "resolved"
    assert case.adapter.set_conflict_group_status(case.gid, "unresolved") == 2
    assert sorted(case.adapter.auto_resolve_settled_conflict_group(case.gid)) == sorted(live)


@pytest.mark.parametrize(
    ("partner", "status"),
    [({"freshness": "GONE"}, "false_positive"), ({"memory_retired": True}, "auto-resolved")],
    ids=["removed", "retired"],
)
def test_ageing_out_does_not_flag_a_memory_whose_partner_was_removed(
    case: _Case, partner: dict[str, Any], status: str
) -> None:
    """``auto-resolved`` is shown in recall for good. A retired partner can be restored, so there
    the confirmed contradiction stays visible."""
    live = case.seed_member("live")
    case.seed_member("partner", **partner)

    assert case.adapter.auto_resolve_settled_conflict_group(case.gid) == [live]
    node = case.nodes()[live]
    assert node["conflict_status"] == status and node.get("conflict_group_id") is None


def test_a_review_removal_does_not_wait_for_a_removed_member(case: _Case) -> None:
    one, two = case.seed_member("one"), case.seed_member("two")
    case.seed_member("removed", freshness="GONE")

    outcome = case.adapter.remove_conflict_member(
        case.gid, one, from_status="unresolved", reviewed_uuids=[two], namespace=case.ns
    )

    assert outcome["removed"] and outcome["dissolved"], outcome
    assert case.group_of(two) is None


def test_a_group_of_removed_members_is_not_an_open_conflict(case: _Case) -> None:
    case.seed_member("removed", freshness="GONE")
    case.seed_member("removed-pending", "pending_llm_review", freshness="GONE")

    overview = case.adapter.fetch_memory_overview(namespace=case.ns)

    assert overview["unresolved_conflict_groups"] == 0
    assert overview["pending_conflict_groups"] == 0
