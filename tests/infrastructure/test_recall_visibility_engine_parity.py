"""Recall-visibility surfaces return the SAME answers on BOTH engines.

Each test seeds one unique namespace, drives a real repository call through
``build_graph_backend``, and asserts one
engine-independent expected value (hard-coded, not merely no-exception).
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.graph_backend import build_graph_backend

pytestmark = [pytest.mark.online]


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "parity.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def ns(store: Any) -> Iterator[str]:
    """One unique namespace per test; every node stamped with it is deleted on teardown."""
    value = f"parity-{uuidlib.uuid4()}"
    yield value
    store.execute(
        "MATCH (n) WHERE n.namespace = $ns OR n.group_id = $ns DETACH DELETE n",
        params={"ns": value},
    )


def _seed_view(store: Any, namespace: str, view_uuid: str, episode_uuids: list[str]) -> None:
    store.execute(
        "CREATE (v:Entity {"
        "uuid: $uuid, is_view: true, view_class: 'FACT', view_audience: 'RECALL', "
        "view_current: true, view_kind: 'fact', view_subject: 'subject', view_value: 'value', "
        "name: 'v', episode_uuids: $episode_uuids, namespace: $ns, group_id: $ns})",
        params={"uuid": view_uuid, "episode_uuids": episode_uuids, "ns": namespace},
    )


def _seed_episode(
    store: Any, namespace: str, episode_uuid: str, *, content: str, retired: bool = False,
) -> None:
    store.execute(
        "CREATE (e:Episodic {"
        "uuid: $uuid, content: $content, name: $content, "
        "processing_state: 'PENDING', processing_status: 'pending', "
        "memory_retired: $retired, namespace: $ns, group_id: $ns})",
        params={"uuid": episode_uuid, "content": content, "retired": retired, "ns": namespace},
    )


def _seed_entity(store: Any, namespace: str, entity_uuid: str, *, scope: str = "PERSISTENT") -> None:
    store.execute(
        "CREATE (n:Entity {uuid: $uuid, name: $uuid, scope: $scope, "
        "namespace: $ns, group_id: $ns})",
        params={"uuid": entity_uuid, "scope": scope, "ns": namespace},
    )


def _mention(store: Any, src_uuid: str, dst_uuid: str, *, src_label: str, dst_label: str) -> None:
    store.execute(
        f"MATCH (a:{src_label} {{uuid: $src}}), (b:{dst_label} {{uuid: $dst}}) "
        "CREATE (a)-[:MENTIONS]->(b)",
        params={"src": src_uuid, "dst": dst_uuid},
    )


def test_list_views_live_provenance_parity(store: Any, ns: str) -> None:
    b = build_graph_backend(store)
    ep_ok = f"ep-ok-{uuidlib.uuid4()}"
    ep_extra = f"ep-extra-{uuidlib.uuid4()}"
    ep_cross = f"ep-cross-{uuidlib.uuid4()}"
    v_ok = f"view-ok-{uuidlib.uuid4()}"
    v_extra = f"view-extra-{uuidlib.uuid4()}"
    v_cross = f"view-cross-{uuidlib.uuid4()}"
    v_dup = f"view-dup-{uuidlib.uuid4()}"
    _seed_episode(store, ns, ep_ok, content="evidence ok")
    _seed_episode(store, ns, ep_extra, content="evidence extra")
    _seed_episode(store, f"other-{uuidlib.uuid4()}", ep_cross, content="evidence cross")
    _seed_view(store, ns, v_ok, [ep_ok])
    _seed_view(store, ns, v_extra, [ep_ok])
    _seed_view(store, ns, v_cross, [ep_cross])
    _seed_view(store, ns, v_dup, [ep_ok, ep_ok])
    _mention(store, ep_ok, v_ok, src_label="Episodic", dst_label="Entity")
    _mention(store, ep_ok, v_extra, src_label="Episodic", dst_label="Entity")
    _mention(store, ep_extra, v_extra, src_label="Episodic", dst_label="Entity")
    _mention(store, ep_cross, v_cross, src_label="Episodic", dst_label="Entity")
    _mention(store, ep_ok, v_dup, src_label="Episodic", dst_label="Entity")
    rows = b.views().list_views(namespace=ns)
    assert [row["uuid"] for row in rows] == [v_ok]


def test_pending_episode_retired_entity_parity(store: Any, ns: str) -> None:
    ep_live = f"ep-live-{uuidlib.uuid4()}"
    ep_retired = f"ep-retired-{uuidlib.uuid4()}"
    ep_other = f"ep-other-{uuidlib.uuid4()}"
    _seed_episode(store, ns, ep_live, content="pending alpha beta")
    _seed_episode(store, ns, ep_retired, content="pending alpha beta", retired=True)
    _seed_episode(store, f"other-{uuidlib.uuid4()}", ep_other, content="pending alpha beta")
    # Only the live, in-namespace episode is counted: the retired row and the other
    # namespace's row are not.
    assert build_graph_backend(store).episodes().count_waiting_episodes(namespace=ns) == 1


@pytest.fixture
def projection_cleanup(store: Any, ns: str) -> Iterator[None]:
    """The waiting projection lives in its own namespace so only the client is counted."""
    yield
    store.execute(
        "MATCH (n) WHERE n.namespace = $ns DETACH DELETE n", params={"ns": f"{ns}-projection"},
    )


def _seed_skipped_client(
    store: Any, namespace: str, client_uuid: str, *,
    projection_state: str = "PENDING", client_namespace: str | None = None,
    scope: str = "PERSISTENT", session_id: str | None = None, erased: bool = False,
) -> None:
    """A raw READY client finished by verbatim skip, and the projection it points at.

    The projection sits in a different namespace, so the raw-state query never counts it and the
    expected totals below are the skipped client's contribution alone.
    """
    projection_uuid = f"pr-{uuidlib.uuid4()}"
    client_ns = client_namespace or namespace
    store.execute(
        "CREATE (p:Episodic {uuid: $puuid, content: 'projection', name: 'projection', "
        "processing_state: $pstate, namespace: $pns, group_id: $pns, scope: 'PERSISTENT'}) "
        "CREATE (c:Episodic {uuid: $cuuid, content: 'client', name: 'client', "
        "processing_state: 'READY', processing_substage: 'verbatim_skipped', "
        "extraction_skipped_for: $puuid, scope: $scope, session_id: $session, "
        "namespace: $ns, group_id: $ns})",
        params={
            "puuid": projection_uuid, "cuuid": client_uuid, "pstate": projection_state,
            "scope": scope, "session": session_id, "ns": client_ns, "pns": f"{namespace}-projection",
        },
    )
    if erased:
        store.execute(
            "MATCH (c:Episodic {uuid: $cuuid}) SET c.erased_at = '2026-12-30T00:00:00+00:00'",
            params={"cuuid": client_uuid},
        )


def _waiting(store: Any, ns: str, **kwargs: Any) -> int:
    return build_graph_backend(store).episodes().count_waiting_episodes(namespace=ns, **kwargs)


@pytest.mark.parametrize(
    ("projection_state", "expected"), [("PENDING", 1), ("ENRICHING", 1), ("READY", 0)],
)
def test_waiting_count_includes_skipped_client_of_waiting_projection(
    store: Any, ns: str, projection_cleanup: None, projection_state: str, expected: int,
) -> None:
    _seed_skipped_client(store, ns, f"cl-{uuidlib.uuid4()}", projection_state=projection_state)
    assert _waiting(store, ns) == expected


def test_waiting_count_skipped_client_in_other_namespace_not_counted(
    store: Any, ns: str, projection_cleanup: None,
) -> None:
    other = f"other-{uuidlib.uuid4()}"
    # The client's own namespace is not the caller's; its projection is waiting.
    _seed_skipped_client(store, ns, f"cl-{uuidlib.uuid4()}", client_namespace=other)
    try:
        assert _waiting(store, ns) == 0
    finally:
        store.execute("MATCH (n) WHERE n.namespace = $ns DETACH DELETE n", params={"ns": other})


def test_waiting_count_erased_skipped_client_not_counted(
    store: Any, ns: str, projection_cleanup: None,
) -> None:
    _seed_skipped_client(store, ns, f"cl-{uuidlib.uuid4()}", erased=True)
    assert _waiting(store, ns) == 0


def test_waiting_count_skipped_client_of_other_session_not_counted(
    store: Any, ns: str, projection_cleanup: None,
) -> None:
    _seed_skipped_client(
        store, ns, f"cl-{uuidlib.uuid4()}", scope="SESSION", session_id="other-session",
    )
    assert _waiting(store, ns, include_session=True, session_id="my-session") == 0


def test_flag_memory_parity(store: Any, ns: str) -> None:
    b = build_graph_backend(store)
    mq = b.memory_queries()
    ent_live = f"ent-live-{uuidlib.uuid4()}"
    ep_live = f"ep-live-{uuidlib.uuid4()}"
    ent_derived = f"ent-derived-{uuidlib.uuid4()}"
    ep_retired = f"ep-retired-{uuidlib.uuid4()}"
    _seed_entity(store, ns, ent_live)
    _seed_episode(store, ns, ep_live, content="live evidence")
    _mention(store, ep_live, ent_live, src_label="Episodic", dst_label="Entity")
    _seed_entity(store, ns, ent_derived)
    _seed_episode(store, ns, ep_retired, content="retired evidence", retired=True)
    _mention(store, ep_retired, ent_derived, src_label="Episodic", dst_label="Entity")
    # One retired and one live mentioning episode: not derived-retired, so it can be flagged.
    ent_mixed = f"ent-mixed-{uuidlib.uuid4()}"
    _seed_entity(store, ns, ent_mixed)
    _mention(store, ep_live, ent_mixed, src_label="Episodic", dst_label="Entity")
    _mention(store, ep_retired, ent_mixed, src_label="Episodic", dst_label="Entity")
    assert mq.flag_memory(ent_mixed) is True
    assert mq.flag_memory(ent_live) is True
    rows = store.execute(
        "MATCH (n:Entity {uuid: $u}) RETURN n.user_flagged AS flagged",
        params={"u": ent_live},
    )
    assert rows[0]["flagged"] is True
    with pytest.raises(ValueError, match="Cannot flag a retired memory"):
        mq.flag_memory(ent_derived)
    rows = store.execute(
        "MATCH (n:Entity {uuid: $u}) RETURN n.user_flagged AS flagged",
        params={"u": ent_derived},
    )
    assert rows[0]["flagged"] is None


def test_promote_memory_sets_promoted_at(store: Any, ns: str) -> None:
    b = build_graph_backend(store)
    mq = b.memory_queries()
    ent = f"ent-promote-{uuidlib.uuid4()}"
    _seed_entity(store, ns, ent, scope="PERSISTENT")
    assert mq.promote_memory(ent) is True
    rows = store.execute(
        "MATCH (n:Entity {uuid: $u}) RETURN n.promoted_at AS promoted_at, n.scope AS scope",
        params={"u": ent},
    )
    assert rows[0]["scope"] == "PROMOTED"
    assert rows[0]["promoted_at"] is not None
    first_promoted_at = rows[0]["promoted_at"]
    assert mq.promote_memory(ent) is True
    rows = store.execute(
        "MATCH (n:Entity {uuid: $u}) RETURN n.promoted_at AS promoted_at",
        params={"u": ent},
    )
    assert rows[0]["promoted_at"] == first_promoted_at


def test_record_stale_anchor_verification_sets_created_at(store: Any, ns: str) -> None:
    b = build_graph_backend(store)
    ent = f"ent-anchor-{uuidlib.uuid4()}"
    _seed_entity(store, ns, ent)
    result = b.tool_events().record_stale_anchor_verification(
        memory_uuid=ent, namespace=ns, path="a.py", outcome="still_valid"
    )
    assert result["accepted"] is True
    rows = store.execute(
        "MATCH (v:StaleAnchorVerification {memory_uuid: $u}) "
        "RETURN v.created_at AS created_at, v.namespace AS namespace",
        params={"u": ent},
    )
    assert len(rows) == 1
    assert rows[0]["namespace"] == ns
    assert rows[0]["created_at"] is not None
