"""Exercise real timeline and View repositories on isolated Neo4j and Falkor fixtures."""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.services.timeline_service import run_recall_timeline

pytestmark = [pytest.mark.online]
_INSTANT = "2026-12-15T00:00:00+00:00"
_ASSERTION_INSTANT = "2025-11-01T00:00:00+00:00"


@pytest.fixture(params=["neo4j", "falkor"])
def timeline_store(request: pytest.FixtureRequest, tmp_path: Path):
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        from menhir.infrastructure.falkor import FalkorLiteRepository

        with FalkorLiteRepository(tmp_path / "default-silo-reads.rdb") as repo:
            yield repo


@pytest.fixture
def fixture_id(timeline_store):
    key = f"silo-read-{uuid.uuid4().hex}"
    yield key
    timeline_store.execute("MATCH (n {test_tag: $tag}) DETACH DELETE n", {"tag": key})


def _seed_timeline(store: Any, key: str) -> None:
    native = build_graph_backend(store).dialect.native
    instant = "$instant" if native else "datetime($instant)"
    store.execute("CREATE (:Entity {uuid: $id, name: $id, test_tag: $tag})", {"id": key, "tag": key})
    for suffix, scope in (("default-subject", ""), ("team-subject", "Team")):
        store.execute(
            "CREATE (:Entity {uuid: $id, name: $id, group_id: $scope, test_tag: $tag})",
            {"id": f"{key}-{suffix}", "tag": key, "scope": scope},
        )
    for suffix, stamp, group in (("a", "default", ""), ("b", None, ""), ("c", "Team", "Team")):
        row = f"{key}-{suffix}"
        store.execute(
            f"""
            MATCH (subject:Entity {{uuid: $subject}}), (scoped:Entity {{uuid: $scoped}})
            CREATE (ep:Episodic {{uuid: $row, content: $row, test_tag: $tag,
                    group_id: $group, namespace: $stamp, valid_at: {instant}}})
            CREATE (:Episodic {{uuid: $receipt, resolved_episode_uuid: $row, test_tag: $tag,
                               group_id: $group, namespace: $stamp}})
            CREATE (ep)-[:MENTIONS]->(subject), (ep)-[:MENTIONS]->(scoped), (ep)-[:MENTIONS]->(scoped)
            """,
            {"subject": key, "scoped": f"{key}-{'team' if group else 'default'}-subject",
             "row": row, "receipt": f"receipt-{row}", "tag": key,
             "group": group, "stamp": stamp, "instant": _INSTANT},
        )
        facts = [("same", "" if suffix in ("a", "b") else "Team"),
                 ("other", "team"), ("unknown", None), ("malformed", ["default"])]
        for label, fact_group in facts:
            store.execute(
                """
                MATCH (subject:Entity {uuid:$subject})
                CREATE (o:Entity {uuid:$fact_id, test_tag:$tag})
                CREATE (subject)-[:RELATES_TO {fact: $fact, group_id: $group, episodes: [$row]}]->(o)
                """,
                {"subject": key, "fact_id": f"{row}-{label}", "tag": key, "fact": label,
                 "group": fact_group, "row": row},
            )


def test_timeline_pages_and_facts_see_both_default_spellings(timeline_store, fixture_id) -> None:
    store, key = timeline_store, fixture_id
    _seed_timeline(store, key)
    graph = build_graph_backend(store)
    ep_a, ep_b, ep_named = (f"{key}-{suffix}" for suffix in "abc")
    default_subject = f"{key}-default-subject"
    page = graph.timeline_page(namespace="", subject_uuid=default_subject, limit=1)
    assert [row["uuid"] for row in page] == [ep_a]
    start = (page[0]["valid_at"], page[0]["created_at"], page[0]["uuid"])
    assert [row["uuid"] for row in graph.timeline_page(
        namespace="default", subject_uuid=default_subject, after=start, limit=2,
    )] == [ep_b]
    assert [row["uuid"] for row in graph.timeline_page(
        namespace=None, subject_uuid=key, limit=5,
    )] == [ep_a, ep_b, ep_named]
    assert [row["uuid"] for row in graph.timeline_page(
        namespace="Team", subject_uuid=f"{key}-team-subject", limit=5,
    )] == [ep_named]
    assert graph.timeline_page(namespace="team", subject_uuid=key, limit=5) == []
    assert graph.timeline_page(namespace="default", subject_uuid=key, limit=5) == []
    assert graph.timeline_page(namespace="Team", subject_uuid=default_subject, limit=5) == []
    assert graph.timeline_anchor(uuid=ep_a, namespace="default")["uuid"] == ep_a
    for scope in ("", "default", None):
        episode_ids = [ep_a, ep_b, ep_named] if scope is None else [ep_a, ep_b]
        facts = graph.timeline_facts(episode_uuids=episode_ids, namespace=scope)
        assert {eid: [f["fact"] for f in rows] for eid, rows in facts.items()} == {
            eid: ["same"] for eid in episode_ids
        }



@pytest.mark.asyncio
async def test_timeline_visible_receipts_keep_historical_label_and_one_order_key(
    timeline_store, fixture_id,
) -> None:
    store, key = timeline_store, fixture_id
    native = build_graph_backend(store).dialect.native
    instant = "$instant" if native else "datetime($instant)"
    store.execute(
        f"""
        CREATE (s:Entity {{uuid:$tag, name:$tag, group_id:$tag, test_tag:$tag}})
        WITH s
        UNWIND $episode_ids AS ep_id
        CREATE (e:Episodic {{uuid:ep_id, group_id:$tag, content:'synthetic note',
                            valid_at:{instant}, test_tag:$tag}})
        CREATE (e)-[:MENTIONS]->(s)
        CREATE (:Episodic {{uuid:ep_id + '-receipt', group_id:$tag,
                           resolved_episode_uuid:ep_id, test_tag:$tag}})
        """,
        {"tag": key, "instant": _INSTANT, "episode_ids": [f"{key}-a", f"{key}-b"]},
    )
    store.execute(
        """
        CREATE (:Episodic {uuid:$tag + '-receipt-history', namespace:$tag,
                           resolved_episode_uuid:$tag + '-a', memory_retired:true, test_tag:$tag})
        """,
        {"tag": key},
    )
    service = SimpleNamespace(graph_adapter=MemoryGraphAdapter(neo4j=store))
    first = await run_recall_timeline(
        service, namespace=key, subject=key, window_from=_INSTANT, limit=1,
    )
    assert [(e.uuid, e.retired) for e in first.entries] == [(f"{key}-a", True)]
    assert first.next_cursor is not None
    second = await run_recall_timeline(
        service, namespace=key, subject=key, cursor=first.next_cursor, limit=1,
    )
    assert [(e.uuid, e.retired) for e in second.entries] == [(f"{key}-b", False)]
    assert second.next_cursor is None
    anchored = await run_recall_timeline(
        service, namespace=key, subject=key, around=f"{key}-receipt-history", limit=1,
    )
    assert [(e.uuid, e.is_anchor, e.retired) for e in anchored.entries] == [
        (f"{key}-a", True, True),
    ]


def _seed_history(store: Any, key: str) -> None:
    instant = "$instant" if build_graph_backend(store).dialect.native else "datetime($instant)"
    store.execute(
        f"""
        CREATE (v:Entity {{uuid: $view, test_tag: $tag, view_kind: 'scalar_history',
                           namespace: 'default', group_id: '', is_view: true, view_current: true,
                           view_class: 'FACT', view_audience: 'RECALL', view_subject_uuid: $tag,
                           episode_uuids: [$source]}})
        CREATE (a:TypedAssertion {{assertion_id: 'a', test_tag: $tag, namespace: '',
                                   value: 1, episode_uuid: $turn, valid_at: {instant}}})
        CREATE (b:TypedAssertion {{assertion_id: 'b', test_tag: $tag, namespace: 'default',
                                   value: 2, valid_at: {instant}}})
        CREATE (c:TypedAssertion {{assertion_id: 'c', test_tag: $tag, namespace: 'Team',
                                   value: 3, valid_at: {instant}}})
        CREATE (d:TypedAssertion {{assertion_id: 'd', test_tag: $tag, value: 4, valid_at: {instant}}})
        CREATE (t:TurnEvidence {{turn_id: $turn, test_tag: $tag, namespace: 'default',
                                 evidence_finalized: true}})
        CREATE (e:Episodic {{uuid: $source, test_tag: $tag, group_id: ''}})-[:ADMITTED_ON]->(t)
        CREATE (e)-[:MENTIONS]->(v)
        CREATE (f:Episodic {{uuid: $wrong, test_tag: $tag, group_id: 'Team'}})-[:ADMITTED_ON]->(t)
        CREATE (v)-[:HISTORY_ENTRY {{operation: 'absolute', ordinal: 0}}]->(a)
        CREATE (v)-[:HISTORY_ENTRY {{operation: 'absolute', ordinal: 1}}]->(c)
        CREATE (v)-[:HISTORY_ENTRY {{operation: 'absolute', ordinal: 2}}]->(d)
        CREATE (v)-[:HISTORY_ENTRY {{operation: 'absolute', ordinal: 3}}]->(b)
        """,
        {"view": f"view-{key}", "tag": key, "turn": f"turn-{key}",
         "source": f"source-{key}", "wrong": f"0-wrong-{key}", "instant": _ASSERTION_INSTANT},
    )


def test_history_count_and_page_have_same_compatible_owner(timeline_store, fixture_id) -> None:
    store, key = timeline_store, fixture_id
    _seed_history(store, key)
    views = build_graph_backend(store).views()
    for scope in ("", "default", "  default ", "   ", None):
        assert [r["uuid"] for r in views.list_recall_visible_scalar_history_views(
            subject_uuid=key, namespace=scope,
        )] == [f"view-{key}"]
        first = views.list_scalar_history_entries(view_uuid=f"view-{key}", namespace=scope, limit=1)
        assert first["total"] == 2 and first["next_offset"] == 1
        assert [(e["assertion_id"], e["source_episode_uuid"], e["turn_id"]) for e in first["entries"]] == [
            ("a", f"source-{key}", f"turn-{key}"),
        ]
        second = views.list_scalar_history_entries(view_uuid=f"view-{key}", namespace=scope, offset=1, limit=1)
        assert second["total"] == 2 and second["next_offset"] is None
        assert [e["assertion_id"] for e in second["entries"]] == ["b"]
    for scope in ("Team", "team"):
        assert views.list_scalar_history_entries(view_uuid=f"view-{key}", namespace=scope) == {
            "entries": [], "total": 0, "next_offset": None,
        }


@pytest.mark.asyncio
async def test_max_timeline_page_still_has_cursors_in_both_directions(
    timeline_store, fixture_id,
) -> None:
    store, key = timeline_store, fixture_id
    instant = "$instant" if build_graph_backend(store).dialect.native else "datetime($instant)"
    store.execute(
        f"""
        CREATE (s:Entity {{uuid:$tag, name:$tag, namespace:'default', test_tag:$tag}})
        WITH s
        UNWIND range(100, 150) AS index
        WITH s, $tag + '-' + toString(index) AS id,
             CASE WHEN index % 2 = 0 THEN 'default' ELSE '' END AS stamp
        CREATE (ep:Episodic {{uuid:id, valid_at:{instant}, namespace:stamp, test_tag:$tag}})
        CREATE (:Episodic {{uuid:id + '-receipt', resolved_episode_uuid:id,
                           group_id:'', test_tag:$tag}})
        CREATE (ep)-[:MENTIONS]->(s)
        """,
        {"tag": key, "instant": _INSTANT},
    )
    service = SimpleNamespace(graph_adapter=MemoryGraphAdapter(neo4j=store))
    expected = [f"{key}-{i}" for i in range(100, 151)]

    first = await run_recall_timeline(
        service, namespace="", subject=key, window_from=_INSTANT, limit=50,
    )
    assert [e.uuid for e in first.entries] == expected[:-1]
    assert first.next_cursor
    last = await run_recall_timeline(
        service, namespace="default", subject=key, cursor=first.next_cursor, limit=50,
    )
    assert [e.uuid for e in last.entries] == expected[-1:]
    assert last.next_cursor is None

    latest = await run_recall_timeline(service, namespace="default", subject=key, limit=50)
    assert [e.uuid for e in latest.entries] == expected[1:]
    assert latest.prev_cursor
    earliest = await run_recall_timeline(
        service, namespace="   ", subject=key, cursor=latest.prev_cursor, limit=50,
    )
    assert [e.uuid for e in earliest.entries] == expected[:1]
    assert earliest.prev_cursor is None


@pytest.mark.asyncio
async def test_timeline_receipt_follows_its_verified_owner_on_global_browse(
    timeline_store, fixture_id,
) -> None:
    store, key = timeline_store, fixture_id
    _seed_timeline(store, key)
    store.execute(
        """
        CREATE (:Episodic {uuid:$compatible, resolved_episode_uuid:$target, group_id:'', test_tag:$tag})
        CREATE (:Episodic {uuid:$other, resolved_episode_uuid:$target, namespace:'GroupB', test_tag:$tag})
        CREATE (:Episodic {uuid:$unknown, resolved_episode_uuid:$target, test_tag:$tag})
        """,
        {"compatible": f"{key}-compatible", "other": f"{key}-other", "unknown": f"{key}-unknown",
         "target": f"{key}-a", "tag": key},
    )
    service = SimpleNamespace(graph_adapter=MemoryGraphAdapter(neo4j=store))
    for anchor in (f"{key}-a", f"{key}-compatible"):
        result = await run_recall_timeline(service, namespace=None, around=anchor, limit=1)
        assert [(e.uuid, e.is_anchor) for e in result.entries] == [(f"{key}-a", True)]
    for receipt in (f"{key}-other", f"{key}-unknown"):
        with pytest.raises(ValueError, match="unknown or hidden memory"):
            await run_recall_timeline(service, namespace=None, around=receipt, limit=1)


@pytest.mark.parametrize(
    ("namespace", "stamp", "legacy_group"), [("", "default", ""), ("Team", "Team", "Team")],
)
def test_history_legacy_episode_links_need_a_known_owner(
    timeline_store, fixture_id, namespace, stamp, legacy_group,
) -> None:
    store, key = timeline_store, fixture_id
    instant = "$instant" if build_graph_backend(store).dialect.native else "datetime($instant)"
    store.execute(
        f"""
        CREATE (v:Entity {{uuid:$tag, namespace:$stamp, test_tag:$tag}})
        CREATE (:Episodic {{uuid:$same, group_id:$legacy_group, test_tag:$tag}})
        CREATE (:Episodic {{uuid:$other, namespace:'Different', test_tag:$tag}})
        CREATE (:TurnEvidence {{turn_id:$turn, namespace:'Different', test_tag:$tag}})
        WITH v
        UNWIND $ids AS row
        CREATE (a:TypedAssertion {{assertion_id:row.id, episode_uuid:row.source,
                                   namespace:$stamp, value:row.ordinal, test_tag:$tag,
                                   valid_at: {instant}}})
        CREATE (v)-[:HISTORY_ENTRY {{operation:'absolute', ordinal:row.ordinal}}]->(a)
        """,
        {"tag": key, "stamp": stamp, "legacy_group": legacy_group, "instant": _ASSERTION_INSTANT,
         "same": f"{key}-episode", "other": f"{key}-other", "turn": f"{key}-turn",
         "ids": [
            {"id": f"{key}-{ordinal}", "ordinal": ordinal, "source": f"{key}-{suffix}"}
            for ordinal, suffix in enumerate(("episode", "other", "turn", "missing"))
         ]},
    )
    views = build_graph_backend(store).views()
    for scope in (namespace, None):
        page = views.list_scalar_history_entries(view_uuid=key, namespace=scope, limit=4)
        assert page["total"] == 1 and page["next_offset"] is None
        assert [(r["ordinal"], r["source_episode_uuid"], r["turn_id"]) for r in page["entries"]] == [
            (0, f"{key}-episode", ""),
        ]
        assert [r["episode_uuid"] for r in page["entries"]] == [f"{key}-episode"]
