"""Entity split read joins: groundings, live mentioning episodes, and split state, on both engines.

Live tests (``@pytest.mark.online``) against the stood-up test instance. Every node is invented
and carries a per-test ``test_tag`` removed on teardown, modelled on
``tests/infrastructure/test_entity_merge_backend_parity.py``.
"""

from __future__ import annotations

import json
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from menhir.domain.entity_split import (
    NEW_ABSENT,
    NEW_FOREIGN,
    NEW_FROM_THIS_SPLIT,
    AssertionGrounding,
    SplitState,
)
from menhir.infrastructure.correlation_queries import CorrelationRepository

if TYPE_CHECKING:
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from menhir.infrastructure.neo4j import Neo4jRepository

    Store = Neo4jRepository | FalkorLiteRepository

pytestmark = pytest.mark.online


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Store]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "entity-split-reads.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def tag(store: Store) -> Iterator[str]:
    value = f"test-entity-split-{uuidlib.uuid4().hex}"
    try:
        yield value
    finally:
        store.execute(
            "MATCH (n) WHERE n.test_tag = $t DETACH DELETE n",
            params={"t": value},
        )


def _entity(
    store: Store,
    tag: str,
    uuid: str,
    name: str,
    namespace: str,
    **extra: object,
) -> None:
    props: dict[str, object] = {
        "uuid": uuid,
        "name": name,
        "test_tag": tag,
        "namespace": namespace,
        "group_id": namespace,
        "freshness": "ACTIVE",
        "scope": "PERSISTENT",
    }
    props.update(extra)
    store.execute("CREATE (n:Entity) SET n += $p", params={"p": props})


def _episode(
    store: Store,
    tag: str,
    uuid: str,
    name: str,
    namespace: str,
    **extra: object,
) -> None:
    props: dict[str, object] = {
        "uuid": uuid,
        "name": name,
        "test_tag": tag,
        "namespace": namespace,
        "group_id": namespace,
    }
    props.update(extra)
    store.execute("CREATE (n:Episodic) SET n += $p", params={"p": props})


def _turn(store: Store, tag: str, turn_id: str, namespace: str) -> None:
    store.execute(
        "CREATE (t:TurnEvidence {turn_id: $id, name: $id, test_tag: $t, "
        "namespace: $ns, group_id: $ns})",
        params={"id": turn_id, "t": tag, "ns": namespace},
    )


def _admitted(store: Store, episode_uuid: str, turn_id: str) -> None:
    store.execute(
        "MATCH (q:Episodic {uuid: $q}), (t:TurnEvidence {turn_id: $tid}) "
        "CREATE (q)-[:ADMITTED_ON]->(t)",
        params={"q": episode_uuid, "tid": turn_id},
    )


def _mention(store: Store, episode_uuid: str, entity_uuid: str) -> None:
    store.execute(
        "MATCH (e:Episodic {uuid: $e}), (o:Entity {uuid: $o}) "
        "CREATE (e)-[:MENTIONS]->(o)",
        params={"e": episode_uuid, "o": entity_uuid},
    )


def _assertion(
    store: Store,
    tag: str,
    uuid: str,
    source_key: str,
    episode_uuid: str,
    entity_uuid: str,
    namespace: str,
) -> None:
    store.execute(
        "MATCH (o:Entity {uuid: $o}) "
        "CREATE (a:TypedAssertion {uuid: $a, source_key: $key, episode_uuid: $episode, "
        "test_tag: $t, namespace: $ns, group_id: $ns}) "
        "CREATE (o)-[:HAS_ASSERTION]->(a)",
        params={
            "o": entity_uuid, "a": uuid, "key": source_key, "episode": episode_uuid,
            "t": tag, "ns": namespace,
        },
    )


def test_turn_grounded_assertion_resolves_queue_to_graphiti_episode(
    store: Store, tag: str
) -> None:
    namespace = f"{tag}-ns"
    original = f"{tag}-orig"
    turn_id = f"{tag}-turn"
    queue_episode = f"{tag}-queue"
    graphiti_episode = f"{tag}-graphiti"
    _entity(store, tag, original, "Mira Sol", namespace)
    _episode(
        store, tag, queue_episode, "Mira Sol queue", namespace,
        resolved_episode_uuid=graphiti_episode,
    )
    _episode(store, tag, graphiti_episode, "Mira Sol Graphiti", namespace)
    _turn(store, tag, turn_id, namespace)
    _admitted(store, queue_episode, turn_id)
    _mention(store, graphiti_episode, original)
    _assertion(
        store, tag, f"{tag}-assertion", "src-turn", turn_id, original, namespace
    )

    repo = CorrelationRepository(store)

    assert repo.fetch_split_groundings(original) == [
        AssertionGrounding("src-turn", (graphiti_episode,))
    ]


def test_turn_with_two_mentioning_episodes_returns_both(
    store: Store, tag: str
) -> None:
    namespace = f"{tag}-ns"
    original = f"{tag}-orig"
    turn_id = f"{tag}-turn"
    first = f"{tag}-first"
    second = f"{tag}-second"
    _entity(store, tag, original, "Takeshi River", namespace)
    _episode(store, tag, first, "Takeshi first memory", namespace)
    _episode(store, tag, second, "Takeshi second memory", namespace)
    _turn(store, tag, turn_id, namespace)
    _admitted(store, first, turn_id)
    _admitted(store, second, turn_id)
    _mention(store, first, original)
    _mention(store, second, original)
    _assertion(
        store, tag, f"{tag}-assertion", "src-two", turn_id, original, namespace
    )

    repo = CorrelationRepository(store)

    assert repo.fetch_split_groundings(original) == [
        AssertionGrounding("src-two", tuple(sorted((first, second))))
    ]


def test_assertion_without_mentioning_episode_returns_empty_tuple(
    store: Store, tag: str
) -> None:
    namespace = f"{tag}-ns"
    original = f"{tag}-orig"
    turn_id = f"{tag}-turn"
    queue_episode = f"{tag}-queue"
    _entity(store, tag, original, "Oren Vale", namespace)
    _episode(store, tag, queue_episode, "Oren queue", namespace)
    _turn(store, tag, turn_id, namespace)
    _admitted(store, queue_episode, turn_id)
    _assertion(
        store, tag, f"{tag}-assertion", "src-empty", turn_id, original, namespace
    )

    repo = CorrelationRepository(store)

    assert repo.fetch_split_groundings(original) == [
        AssertionGrounding("src-empty", ())
    ]


def test_list_split_episodes_excludes_retired_withheld_other_namespace_and_erasing(
    store: Store, tag: str
) -> None:
    namespace = f"{tag}-ns"
    other_namespace = f"{tag}-other"
    original = f"{tag}-orig"
    live = f"{tag}-live"
    retired = f"{tag}-retired"
    withheld = f"{tag}-withheld"
    foreign = f"{tag}-foreign"
    erasing = f"{tag}-erasing"
    _entity(store, tag, original, "Priya Lantern", namespace)
    _episode(store, tag, live, "Priya live", namespace)
    _episode(store, tag, retired, "Priya retired", namespace, memory_retired=True)
    _episode(
        store, tag, withheld, "Priya withheld", namespace,
        processing_substage="deleted_by_user",
    )
    _episode(store, tag, foreign, "Priya foreign", other_namespace)
    _episode(store, tag, erasing, "Priya erasing", namespace)
    store.execute(
        "CREATE (:ErasureMarker {subject_uuid: $e, test_tag: $t})",
        params={"e": erasing, "t": tag},
    )
    for episode in (live, retired, withheld, foreign, erasing):
        _mention(store, episode, original)

    repo = CorrelationRepository(store)

    assert repo.list_split_episodes(original, namespace=namespace) == [live]
    # An unscoped caller still never gets an episode from outside the entity's own silo.
    assert repo.list_split_episodes(original, namespace=None) == [live]


def test_list_split_episodes_returns_empty_when_entity_outside_caller_namespace(
    store: Store, tag: str
) -> None:
    caller_namespace = f"{tag}-caller"
    own_namespace = f"{tag}-own"
    original = f"{tag}-orig"
    episode = f"{tag}-ep"
    _entity(store, tag, original, "Sora Wick", own_namespace)
    _episode(store, tag, episode, "Sora own", own_namespace)
    _mention(store, episode, original)

    repo = CorrelationRepository(store)

    assert repo.list_split_episodes(original, namespace=caller_namespace) == []
    assert repo.list_split_episodes(original, namespace=own_namespace) == [episode]


def test_fetch_split_state_absent_and_audit_flag(
    store: Store, tag: str
) -> None:
    namespace = f"{tag}-ns"
    original = f"{tag}-orig"
    missing_original = f"{tag}-missing-original"
    missing_new = f"{tag}-missing-new"
    op_id = f"{tag}-op"
    other_op = f"{tag}-other-op"
    _entity(
        store, tag, original, "Elio Marsh", namespace,
        split_audit=[json.dumps({"op_id": op_id}, sort_keys=True, separators=(",", ":"))],
    )

    repo = CorrelationRepository(store)

    assert repo.fetch_split_state(missing_original, missing_new, op_id) == SplitState(
        original_present=False, new_node=NEW_ABSENT, audit_recorded=False
    )
    assert repo.fetch_split_state(original, missing_new, op_id) == SplitState(
        original_present=True, new_node=NEW_ABSENT, audit_recorded=True
    )
    assert repo.fetch_split_state(original, missing_new, other_op) == SplitState(
        original_present=True, new_node=NEW_ABSENT, audit_recorded=False
    )


def test_fetch_split_state_this_split_foreign_and_non_entity(
    store: Store, tag: str
) -> None:
    namespace = f"{tag}-ns"
    original = f"{tag}-orig"
    op_id = f"{tag}-op"
    this_split = f"{tag}-new"
    foreign = f"{tag}-foreign"
    non_entity = f"{tag}-nonentity"
    _entity(
        store, tag, original, "Nadia Huron", namespace,
        split_audit=[json.dumps({"op_id": op_id}, sort_keys=True, separators=(",", ":"))],
    )
    _entity(
        store, tag, this_split, "Nadia Huron", namespace,
        split_from=original, split_by_op=op_id,
    )
    _entity(
        store, tag, foreign, "Nadia Huron foreign", namespace,
        split_from=f"{tag}-someone-else", split_by_op=op_id,
    )
    _episode(
        store, tag, non_entity, "Nadia non-entity", namespace,
        split_from=original, split_by_op=op_id,
    )

    repo = CorrelationRepository(store)

    assert repo.fetch_split_state(original, this_split, op_id) == SplitState(
        original_present=True, new_node=NEW_FROM_THIS_SPLIT, audit_recorded=True
    )
    assert repo.fetch_split_state(original, foreign, op_id) == SplitState(
        original_present=True, new_node=NEW_FOREIGN, audit_recorded=True
    )
    assert repo.fetch_split_state(original, non_entity, op_id) == SplitState(
        original_present=True, new_node=NEW_FOREIGN, audit_recorded=True
    )


def test_fetch_split_state_treats_a_shared_new_uuid_as_foreign(store: Store, tag: str) -> None:
    original, new, op_id = f"{tag}-orig", f"{tag}-new", f"{tag}-op"
    _entity(store, tag, original, "Ines Calder", f"{tag}-ns")
    _entity(store, tag, new, "Ines Calder", f"{tag}-ns", split_from=original, split_by_op=op_id)
    _episode(store, tag, new, "Ines duplicate", f"{tag}-ns")

    state = CorrelationRepository(store).fetch_split_state(original, new, op_id)

    assert state.new_node == NEW_FOREIGN
