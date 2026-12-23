"""The candidate-mention ingest saga on BOTH graph engines, through the production entry points.

Ingesting a mention-form candidate is a saga: ``claim_candidate_ingest`` moves a ``pending``/
``failed`` candidate to ``ingesting`` with a fresh token and no subject; ``set_candidate_episode``
records the evidence episode under that token; ``bind_candidate_subject`` then flips it to
``binding`` with the resolved subject and the namespace's erasure epoch; and
``fail_candidate_approval`` returns an unfinished claim to ``failed`` with an error code so the
next attempt can claim it again. Rejection is its own CAS: ``begin_candidate_reject`` moves
``pending``/``failed`` to ``rejecting``, ``abort_candidate_reject`` returns a ``rejecting``
candidate to ``failed`` with an error code, and ``reject_candidate`` deletes only a candidate
that is not mid-approval. These tests build the same graph on Neo4j and FalkorDBLite and assert
what each engine does: a claim from ``pending`` and from ``failed`` both win, a claim on
``rejecting`` or ``binding`` loses, a stale token writes nothing, a subject in another namespace
cannot be bound, the bind records the fence epoch, and reject refuses an ``ingesting`` or
``binding`` candidate.

This mirrors ``tests/infrastructure/test_candidate_approval_backend_parity.py``: the same
fixtures and helpers, copied rather than imported. It is a live test
(``@pytest.mark.online``): run it against the stood-up test instances, not in CI's offline
selection. All names are invented.
"""

from __future__ import annotations

import json
import threading
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.candidate_write import build_candidate_write
from menhir.domain.ingest import CopySource
from menhir.domain.structured_candidate import parse_structured_candidate
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import CopyFenced, read_copy_epoch

_T1 = "2023-01-01T00:00:00+00:00"
_T2 = "2023-05-20T00:00:00+00:00"
_QUOTE = "Apollo Service seats 6"
_ATTRIBUTE = "seats"
_VALUE = 6
_NAMESPACE = "default"
_TIER = "user"
_STARTED_AT = "2023-06-01T00:00:00+00:00"


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "candidate-mention.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _is_falkor(store: Any) -> bool:
    from menhir.infrastructure.falkor import FalkorLiteRepository

    return isinstance(store, FalkorLiteRepository)


def _count(store: Any, cypher: str, **params: Any) -> int:
    rows = store.execute(cypher, params=params)
    return int(rows[0]["c"]) if rows else 0


def _cleanup(store: Any, tag: str) -> None:
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": tag})


def _seed_subject(store: Any, tag: str, uuid: str, namespace: str) -> None:
    store.execute(
        """
        CREATE (n:Entity {uuid:$u, name:'Apollo Service', test_tag:$t, namespace:$ns,
                          group_id:$ns, freshness:'ACTIVE', scope:'PERSISTENT'})
        """,
        params={"u": uuid, "t": tag, "ns": namespace},
    )


def _seed_candidate(
    store: Any,
    tag: str,
    *,
    candidate_uuid: str,
    namespace: str,
    approval_token: str,
    approval_state: str = "binding",
    approval_subject_uuid: str | None = None,
    approval_erasure_epoch: int = 0,
    approval_started_at: str | None = None,
    approval_episode_uuid: str | None = None,
    structured_json: str | None = None,
) -> None:
    store.execute(
        """
        CREATE (c:Entity {uuid:$c, name:'Apollo Service seats', test_tag:$t, namespace:$ns,
                          group_id:$ns, freshness:'ACTIVE', scope:'CANDIDATE',
                          candidate_structured:$structured,
                          approval_state:$state, approval_token:$token,
                          approval_subject_uuid:$subject, approval_erasure_epoch:$epoch,
                          approval_started_at:$started_at,
                          approval_episode_uuid:$episode_uuid})
        """,
        params={
            "c": candidate_uuid, "t": tag, "ns": namespace,
            "structured": structured_json,
            "state": approval_state, "token": approval_token,
            "subject": approval_subject_uuid, "epoch": approval_erasure_epoch,
            "started_at": approval_started_at, "episode_uuid": approval_episode_uuid,
        },
    )


def _structured_json(subject_uuid: str) -> str:
    """The canonical ``candidate_structured`` JSON a structured candidate stores."""

    return json.dumps(
        {
            "entity_uuid": subject_uuid,
            "rows": [
                {
                    "attribute": _ATTRIBUTE,
                    "value_kind": "count",
                    "unit": "",
                    "operation": "absolute",
                    "scope": "",
                    "value": _VALUE,
                    "at": _T2,
                    "quote": _QUOTE,
                }
            ],
        }
    )


def _candidate_state(store: Any, candidate_uuid: str) -> dict[str, Any]:
    rows = store.execute(
        "MATCH (c:Entity {uuid: $c}) RETURN c.scope AS scope, c.freshness AS freshness, "
        "c.approval_state AS approval_state, c.approval_token AS approval_token, "
        "c.approval_subject_uuid AS approval_subject_uuid, "
        "c.approval_erasure_epoch AS approval_erasure_epoch, "
        "c.approval_attempts AS approval_attempts, c.approval_error AS approval_error, "
        "c.approval_episode_uuid AS approval_episode_uuid",
        params={"c": candidate_uuid},
    )
    assert rows, candidate_uuid
    return dict(rows[0])


def _candidate_exists(store: Any, candidate_uuid: str) -> bool:
    return _count(
        store,
        "MATCH (c:Entity {uuid: $c}) RETURN count(c) AS c",
        c=candidate_uuid,
    ) == 1


def _set_fence_epoch(store: Any, namespace: str, epoch: int) -> None:
    store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "SET f.erasure_epoch = $epoch, f.generation = coalesce(f.generation, 0), "
        "f.erasing_ops = coalesce(f.erasing_ops, [])",
        params={"ns": namespace, "epoch": epoch},
    )


def _claim_ingest(
    adapter: MemoryGraphAdapter,
    *,
    candidate_uuid: str,
    namespace: str,
    token: str,
) -> dict[str, Any] | None:
    return adapter.claim_candidate_ingest(
        uuid=candidate_uuid,
        namespace=namespace,
        token=token,
        tier=_TIER,
        started_at=_STARTED_AT,
    )


@pytest.fixture
def mention_graph(store: Any) -> Iterator[dict[str, str]]:
    """A subject, a pending structured candidate, and the namespace fence."""

    tag = f"test-candidate-mention-{uuidlib.uuid4()}"
    ids = {
        "tag": tag,
        "subject": str(uuidlib.uuid4()),
        "candidate": str(uuidlib.uuid4()),
        "token": f"{tag}-token",
    }
    _seed_subject(store, tag, ids["subject"], _NAMESPACE)
    _seed_candidate(
        store,
        tag,
        candidate_uuid=ids["candidate"],
        namespace=_NAMESPACE,
        approval_token="",
        approval_state="pending",
        approval_subject_uuid=None,
        approval_erasure_epoch=0,
        approval_started_at=None,
        approval_episode_uuid=None,
        structured_json=_structured_json(ids["subject"]),
    )
    store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "ON CREATE SET f.generation = 0, f.erasure_epoch = 0, f.erasing_ops = []",
        params={"ns": _NAMESPACE},
    )
    yield ids
    _cleanup(store, tag)


@pytest.mark.online
def test_claim_ingest_from_pending_and_failed(
    store: Any, mention_graph: dict[str, str]
) -> None:
    """Fails if a claim from pending or failed does not move to ingesting with a fresh token."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = mention_graph["tag"]
    candidate = mention_graph["candidate"]
    first = f"{tag}-token-1"
    second = f"{tag}-token-2"

    claimed = _claim_ingest(
        adapter, candidate_uuid=candidate, namespace=_NAMESPACE, token=first
    )
    assert claimed is not None
    assert claimed["approval_state"] == "ingesting"
    assert claimed["approval_token"] == first
    assert claimed["approval_subject_uuid"] is None
    assert claimed["approval_attempts"] == 1
    assert claimed["approval_episode_uuid"] is None
    assert claimed["namespace"] == _NAMESPACE

    state = _candidate_state(store, candidate)
    assert state["approval_state"] == "ingesting"
    assert state["approval_token"] == first
    assert state["approval_subject_uuid"] is None
    assert state["approval_attempts"] == 1

    assert adapter.fail_candidate_approval(
        uuid=candidate, namespace=_NAMESPACE, token=first, code="boom"
    ) is True
    assert _candidate_state(store, candidate)["approval_state"] == "failed"

    reclaimed = _claim_ingest(
        adapter, candidate_uuid=candidate, namespace=_NAMESPACE, token=second
    )
    assert reclaimed is not None
    assert reclaimed["approval_state"] == "ingesting"
    assert reclaimed["approval_token"] == second
    assert reclaimed["approval_subject_uuid"] is None
    assert reclaimed["approval_attempts"] == 2
    assert reclaimed["approval_episode_uuid"] is None
    assert reclaimed["namespace"] == _NAMESPACE

    state = _candidate_state(store, candidate)
    assert state["approval_state"] == "ingesting"
    assert state["approval_token"] == second
    assert state["approval_attempts"] == 2


@pytest.mark.online
def test_claim_ingest_refuses_rejecting_and_binding(
    store: Any, mention_graph: dict[str, str]
) -> None:
    """Fails if a claim wins on a candidate that is already rejecting or binding."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = mention_graph["tag"]
    subject = mention_graph["subject"]

    rejecting = str(uuidlib.uuid4())
    _seed_candidate(
        store,
        tag,
        candidate_uuid=rejecting,
        namespace=_NAMESPACE,
        approval_token="",
        approval_state="rejecting",
        approval_subject_uuid=None,
        approval_erasure_epoch=0,
        approval_started_at=None,
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )
    assert _claim_ingest(
        adapter,
        candidate_uuid=rejecting,
        namespace=_NAMESPACE,
        token=f"{tag}-rejecting-token",
    ) is None
    state = _candidate_state(store, rejecting)
    assert state["approval_state"] == "rejecting"
    assert state["approval_token"] == ""
    assert state["approval_attempts"] is None

    binding = str(uuidlib.uuid4())
    _seed_candidate(
        store,
        tag,
        candidate_uuid=binding,
        namespace=_NAMESPACE,
        approval_token=f"{tag}-binding-token",
        approval_state="binding",
        approval_subject_uuid=subject,
        approval_erasure_epoch=0,
        approval_started_at=_STARTED_AT,
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )
    assert _claim_ingest(
        adapter,
        candidate_uuid=binding,
        namespace=_NAMESPACE,
        token=f"{tag}-binding-token-2",
    ) is None
    state = _candidate_state(store, binding)
    assert state["approval_state"] == "binding"
    assert state["approval_token"] == f"{tag}-binding-token"
    assert state["approval_attempts"] is None


@pytest.mark.online
def test_set_episode_requires_the_live_ingesting_token(
    store: Any, mention_graph: dict[str, str]
) -> None:
    """Fails if a stale token or a non-ingesting state can still stamp the episode uuid."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = mention_graph["tag"]
    candidate = mention_graph["candidate"]
    token = f"{tag}-token-1"
    episode = str(uuidlib.uuid4())

    claimed = _claim_ingest(
        adapter, candidate_uuid=candidate, namespace=_NAMESPACE, token=token
    )
    assert claimed is not None

    assert adapter.set_candidate_episode(
        uuid=candidate,
        namespace=_NAMESPACE,
        token=f"{tag}-stale-token",
        episode_uuid=episode,
    ) is False
    assert _candidate_state(store, candidate)["approval_episode_uuid"] is None

    assert adapter.set_candidate_episode(
        uuid=candidate, namespace=_NAMESPACE, token=token, episode_uuid=episode
    ) is True
    assert _candidate_state(store, candidate)["approval_episode_uuid"] == episode

    binding = str(uuidlib.uuid4())
    binding_token = f"{tag}-binding-token"
    _seed_candidate(
        store,
        tag,
        candidate_uuid=binding,
        namespace=_NAMESPACE,
        approval_token=binding_token,
        approval_state="binding",
        approval_subject_uuid=mention_graph["subject"],
        approval_erasure_epoch=0,
        approval_started_at=_STARTED_AT,
        approval_episode_uuid=None,
        structured_json=_structured_json(mention_graph["subject"]),
    )
    assert adapter.set_candidate_episode(
        uuid=binding,
        namespace=_NAMESPACE,
        token=binding_token,
        episode_uuid=episode,
    ) is False
    assert _candidate_state(store, binding)["approval_episode_uuid"] is None


@pytest.mark.online
def test_bind_subject_requires_live_token_and_same_namespace_subject(
    store: Any, mention_graph: dict[str, str]
) -> None:
    """Fails if a stale token or a foreign-namespace subject binds, or the epoch is not stored."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = mention_graph["tag"]
    candidate = mention_graph["candidate"]
    subject = mention_graph["subject"]
    token = f"{tag}-token-1"
    other_namespace = f"{tag}-other-ns"
    foreign_subject = str(uuidlib.uuid4())
    _seed_subject(store, tag, foreign_subject, other_namespace)

    claimed = _claim_ingest(
        adapter, candidate_uuid=candidate, namespace=_NAMESPACE, token=token
    )
    assert claimed is not None

    assert adapter.bind_candidate_subject(
        uuid=candidate,
        namespace=_NAMESPACE,
        token=f"{tag}-stale-token",
        subject_uuid=subject,
    ) is None
    assert _candidate_state(store, candidate)["approval_state"] == "ingesting"

    assert adapter.bind_candidate_subject(
        uuid=candidate,
        namespace=_NAMESPACE,
        token=token,
        subject_uuid=foreign_subject,
    ) is None
    state = _candidate_state(store, candidate)
    assert state["approval_state"] == "ingesting"
    assert state["approval_subject_uuid"] is None

    _set_fence_epoch(store, _NAMESPACE, 3)
    bound = adapter.bind_candidate_subject(
        uuid=candidate, namespace=_NAMESPACE, token=token, subject_uuid=subject
    )
    assert bound is not None
    assert bound["approval_state"] == "binding"
    assert bound["approval_subject_uuid"] == subject
    assert bound["approval_erasure_epoch"] == 3
    assert bound["namespace"] == _NAMESPACE

    state = _candidate_state(store, candidate)
    assert state["approval_state"] == "binding"
    assert state["approval_subject_uuid"] == subject
    assert state["approval_erasure_epoch"] == 3


@pytest.mark.online
def test_reject_cas_moves_pending_and_failed_and_aborts_to_failed(
    store: Any, mention_graph: dict[str, str]
) -> None:
    """Fails if begin refuses pending/failed, accepts ingesting, or abort does not fail it."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = mention_graph["tag"]
    subject = mention_graph["subject"]

    pending = mention_graph["candidate"]
    begun = adapter.begin_candidate_reject(uuid=pending, namespace=_NAMESPACE)
    assert begun is not None
    assert begun["approval_state"] == "rejecting"
    assert _candidate_state(store, pending)["approval_state"] == "rejecting"

    assert adapter.abort_candidate_reject(
        uuid=pending, namespace=_NAMESPACE, code="erase_failed"
    ) is True
    state = _candidate_state(store, pending)
    assert state["approval_state"] == "failed"
    assert state["approval_error"] == "erase_failed"

    failed = str(uuidlib.uuid4())
    _seed_candidate(
        store,
        tag,
        candidate_uuid=failed,
        namespace=_NAMESPACE,
        approval_token="",
        approval_state="failed",
        approval_subject_uuid=None,
        approval_erasure_epoch=0,
        approval_started_at=None,
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )
    begun = adapter.begin_candidate_reject(uuid=failed, namespace=_NAMESPACE)
    assert begun is not None
    assert begun["approval_state"] == "rejecting"
    assert _candidate_state(store, failed)["approval_state"] == "rejecting"

    ingesting = str(uuidlib.uuid4())
    ingesting_token = f"{tag}-ingesting-token"
    _seed_candidate(
        store,
        tag,
        candidate_uuid=ingesting,
        namespace=_NAMESPACE,
        approval_token=ingesting_token,
        approval_state="ingesting",
        approval_subject_uuid=None,
        approval_erasure_epoch=0,
        approval_started_at=_STARTED_AT,
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )
    assert adapter.begin_candidate_reject(uuid=ingesting, namespace=_NAMESPACE) is None
    state = _candidate_state(store, ingesting)
    assert state["approval_state"] == "ingesting"
    assert state["approval_token"] == ingesting_token


@pytest.mark.online
def test_reject_candidate_deletes_rejecting_and_refuses_ingesting_and_binding(
    store: Any, mention_graph: dict[str, str]
) -> None:
    """Fails if reject deletes a candidate mid-approval, or refuses a rejecting one."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = mention_graph["tag"]
    subject = mention_graph["subject"]

    rejecting = mention_graph["candidate"]
    begun = adapter.begin_candidate_reject(uuid=rejecting, namespace=_NAMESPACE)
    assert begun is not None
    assert _candidate_state(store, rejecting)["approval_state"] == "rejecting"
    # Only the claim holder may delete a rejecting candidate (S5).
    assert adapter.reject_candidate(rejecting, namespace=_NAMESPACE) is False
    assert adapter.reject_candidate(rejecting, namespace=_NAMESPACE, reject_token="other") is False
    assert adapter.reject_candidate(
        rejecting, namespace=_NAMESPACE, reject_token=begun["approval_reject_token"]
    ) is True
    assert _candidate_exists(store, rejecting) is False

    ingesting = str(uuidlib.uuid4())
    _seed_candidate(
        store,
        tag,
        candidate_uuid=ingesting,
        namespace=_NAMESPACE,
        approval_token=f"{tag}-ingesting-token",
        approval_state="ingesting",
        approval_subject_uuid=None,
        approval_erasure_epoch=0,
        approval_started_at=_STARTED_AT,
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )
    before = _candidate_state(store, ingesting)
    assert adapter.reject_candidate(ingesting, namespace=_NAMESPACE) is False
    assert _candidate_exists(store, ingesting) is True
    assert _candidate_state(store, ingesting) == before

    binding = str(uuidlib.uuid4())
    _seed_candidate(
        store,
        tag,
        candidate_uuid=binding,
        namespace=_NAMESPACE,
        approval_token=f"{tag}-binding-token",
        approval_state="binding",
        approval_subject_uuid=subject,
        approval_erasure_epoch=0,
        approval_started_at=_STARTED_AT,
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )
    before = _candidate_state(store, binding)
    assert adapter.reject_candidate(binding, namespace=_NAMESPACE) is False
    assert _candidate_exists(store, binding) is True
    assert _candidate_state(store, binding) == before


@pytest.mark.online
def test_fail_approval_fails_ingesting_and_refuses_a_stale_token(
    store: Any, mention_graph: dict[str, str]
) -> None:
    """Fails if an ingesting claim cannot be failed, or a stale token fails a live claim."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = mention_graph["tag"]
    candidate = mention_graph["candidate"]
    subject = mention_graph["subject"]
    token = f"{tag}-token-1"

    claimed = _claim_ingest(
        adapter, candidate_uuid=candidate, namespace=_NAMESPACE, token=token
    )
    assert claimed is not None
    assert claimed["approval_state"] == "ingesting"

    assert adapter.fail_candidate_approval(
        uuid=candidate, namespace=_NAMESPACE, token=f"{tag}-stale-token", code="boom"
    ) is False
    state = _candidate_state(store, candidate)
    assert state["approval_state"] == "ingesting"
    assert state["approval_error"] is None

    assert adapter.fail_candidate_approval(
        uuid=candidate, namespace=_NAMESPACE, token=token, code="boom"
    ) is True
    state = _candidate_state(store, candidate)
    assert state["approval_state"] == "failed"
    assert state["approval_error"] == "boom"

    binding = str(uuidlib.uuid4())
    binding_token = f"{tag}-binding-token"
    _seed_candidate(
        store,
        tag,
        candidate_uuid=binding,
        namespace=_NAMESPACE,
        approval_token=binding_token,
        approval_state="binding",
        approval_subject_uuid=subject,
        approval_erasure_epoch=0,
        approval_started_at=_STARTED_AT,
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )
    assert adapter.fail_candidate_approval(
        uuid=binding, namespace=_NAMESPACE, token=f"{tag}-stale-token", code="boom"
    ) is False
    state = _candidate_state(store, binding)
    assert state["approval_state"] == "binding"
    assert state["approval_error"] is None


@pytest.mark.online
def test_list_stuck_candidate_approvals_returns_ingesting_and_old_binding(
    store: Any, mention_graph: dict[str, str]
) -> None:
    """Fails if the scheduler read misses an ingesting or old binding, or returns a fresh one."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = mention_graph["tag"]
    subject = mention_graph["subject"]
    old_started_at = "2023-01-01T00:00:00+00:00"
    new_started_at = "2023-06-01T00:00:00+00:00"
    cutoff = "2023-03-01T00:00:00+00:00"

    # Distinct ISO instants in one format and offset, so the string comparison in the statement
    # (`approval_started_at < $binding_older_than`) and the ORDER BY are chronological.
    ingesting = str(uuidlib.uuid4())
    _seed_candidate(
        store,
        tag,
        candidate_uuid=ingesting,
        namespace=_NAMESPACE,
        approval_token=f"{tag}-ingesting-token",
        approval_state="ingesting",
        approval_subject_uuid=None,
        approval_erasure_epoch=0,
        approval_started_at="2023-01-01T00:00:00+00:00",
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )
    old_binding = str(uuidlib.uuid4())
    _seed_candidate(
        store,
        tag,
        candidate_uuid=old_binding,
        namespace=_NAMESPACE,
        approval_token=f"{tag}-old-binding-token",
        approval_state="binding",
        approval_subject_uuid=subject,
        approval_erasure_epoch=0,
        approval_started_at="2023-02-01T00:00:00+00:00",
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )
    new_binding = str(uuidlib.uuid4())
    _seed_candidate(
        store,
        tag,
        candidate_uuid=new_binding,
        namespace=_NAMESPACE,
        approval_token=f"{tag}-new-binding-token",
        approval_state="binding",
        approval_subject_uuid=subject,
        approval_erasure_epoch=0,
        approval_started_at=new_started_at,
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )
    pending = str(uuidlib.uuid4())
    _seed_candidate(
        store,
        tag,
        candidate_uuid=pending,
        namespace=_NAMESPACE,
        approval_token="",
        approval_state="pending",
        approval_subject_uuid=None,
        approval_erasure_epoch=0,
        approval_started_at=None,
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )
    failed = str(uuidlib.uuid4())
    _seed_candidate(
        store,
        tag,
        candidate_uuid=failed,
        namespace=_NAMESPACE,
        approval_token="",
        approval_state="failed",
        approval_subject_uuid=None,
        approval_erasure_epoch=0,
        approval_started_at=None,
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )
    unstructured = str(uuidlib.uuid4())
    _seed_candidate(
        store,
        tag,
        candidate_uuid=unstructured,
        namespace=_NAMESPACE,
        approval_token=f"{tag}-unstructured-token",
        approval_state="ingesting",
        approval_subject_uuid=None,
        approval_erasure_epoch=0,
        approval_started_at=old_started_at,
        approval_episode_uuid=None,
        structured_json=None,
    )

    rows = adapter.list_stuck_candidate_approvals(
        binding_older_than=cutoff, limit=100
    )
    mine = [row for row in rows if row["uuid"] in {ingesting, old_binding, new_binding}]
    assert {row["uuid"] for row in mine} == {ingesting, old_binding}
    assert [row["uuid"] for row in mine] == [ingesting, old_binding]
    for row in mine:
        assert set(row) == {"uuid", "namespace", "approval_state"}
        assert row["namespace"] == _NAMESPACE
    assert {row["uuid"]: row["approval_state"] for row in mine} == {
        ingesting: "ingesting",
        old_binding: "binding",
    }
    assert new_binding not in {row["uuid"] for row in rows}
    assert pending not in {row["uuid"] for row in rows}
    assert failed not in {row["uuid"] for row in rows}
    assert unstructured not in {row["uuid"] for row in rows}

    limited = adapter.list_stuck_candidate_approvals(binding_older_than=cutoff, limit=1)
    assert len(limited) == 1


def _surface(name: str, role: str | None = None, kind: str = "person") -> str:
    payload: dict[str, str] = {"k": kind, "s": name}
    if role is not None:
        payload["r"] = role
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


@pytest.fixture
def mention_candidates_graph(store: Any) -> Iterator[dict[str, str]]:
    """A queue episode and its twin, each mentioning entities, plus every excluded shape."""

    tag = f"test-mention-candidates-{uuidlib.uuid4()}"
    ids = {
        "tag": tag,
        "queue": f"{tag}-queue",
        "twin": f"{tag}-twin",
        "unrelated": f"{tag}-unrelated",
        "ann": f"{tag}-ann",
        "bob": f"{tag}-bob",
        "candidate": f"{tag}-candidate",
        "gone": f"{tag}-gone",
        "retired": f"{tag}-retired",
        "other_ns": f"{tag}-other-ns",
        "unrelated_entity": f"{tag}-unrelated-entity",
    }
    store.execute(
        """
        CREATE (q:Episodic {uuid:$queue, name:'queue episode', test_tag:$t, group_id:'default',
                            namespace:'default', resolved_episode_uuid:$twin,
                            valid_at:$t1, created_at:$t1})
        CREATE (g:Episodic {uuid:$twin, name:'twin episode', test_tag:$t, group_id:'default',
                            namespace:'default', valid_at:$t1, created_at:$t1})
        CREATE (u:Episodic {uuid:$unrelated, name:'unrelated episode', test_tag:$t,
                            group_id:'default', namespace:'default', valid_at:$t2,
                            created_at:$t2})
        CREATE (ann:Entity:Person {uuid:$ann, name:'Ann Kin', test_tag:$t, namespace:'default',
                                   group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT',
                                   entity_kind:'person'})
        CREATE (bob:Entity {uuid:$bob, name:'Bob Kin', test_tag:$t, namespace:'default',
                            group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT'})
        CREATE (cand:Entity {uuid:$candidate, name:'Cara Candidate', test_tag:$t,
                             namespace:'default', group_id:'default', freshness:'ACTIVE',
                             scope:'CANDIDATE'})
        CREATE (gone:Entity {uuid:$gone, name:'Dan Gone', test_tag:$t, namespace:'default',
                             group_id:'default', freshness:'GONE', scope:'PERSISTENT'})
        CREATE (ret:Entity {uuid:$retired, name:'Eve Retired', test_tag:$t, namespace:'default',
                            group_id:'default', freshness:'ACTIVE', scope:'PERSISTENT',
                            memory_retired:true})
        CREATE (other:Entity {uuid:$other_ns, name:'Fay Other', test_tag:$t,
                              namespace:'other-ns', group_id:'other-ns', freshness:'ACTIVE',
                              scope:'PERSISTENT'})
        CREATE (ue:Entity {uuid:$unrelated_entity, name:'Gus Unrelated', test_tag:$t,
                           namespace:'default', group_id:'default', freshness:'ACTIVE',
                           scope:'PERSISTENT'})
        CREATE (q)-[:MENTIONS {surfaces:$surf_ann}]->(ann)
        CREATE (g)-[:MENTIONS {surfaces:$surf_ann_twin}]->(ann)
        CREATE (q)-[:MENTIONS {surfaces:$surf_bob}]->(bob)
        CREATE (q)-[:MENTIONS {surfaces:$surf_bob}]->(cand)
        CREATE (q)-[:MENTIONS {surfaces:$surf_bob}]->(gone)
        CREATE (q)-[:MENTIONS {surfaces:$surf_bob}]->(ret)
        CREATE (q)-[:MENTIONS {surfaces:$surf_bob}]->(other)
        CREATE (u)-[:MENTIONS {surfaces:$surf_bob}]->(ue)
        """,
        params={
            **ids, "t": tag, "t1": _T1, "t2": _T2,
            "surf_ann": [_surface("Ann", role="sister")],
            "surf_ann_twin": [_surface("Ann Kin")],
            "surf_bob": [_surface("Bob")],
        },
    )
    yield ids
    _cleanup(store, tag)


@pytest.mark.online
def test_fetch_mention_candidates_merges_surfaces_and_excludes_unbindable(
    store: Any, mention_candidates_graph: dict[str, str]
) -> None:
    """Fails if a mention row loses a surface, or an unbindable entity is offered."""

    adapter = MemoryGraphAdapter(neo4j=store)
    ids = mention_candidates_graph
    rows = adapter.fetch_mention_candidates(
        episode_uuid=ids["queue"], namespace=_NAMESPACE
    )
    by_uuid = {row["uuid"]: row for row in rows}

    assert set(by_uuid) == {ids["ann"], ids["bob"]}
    ann = by_uuid[ids["ann"]]
    assert ann["name"] == "Ann Kin"
    assert ann["entity_kind"] == "person"
    assert set(ann["labels"]) == {"Entity", "Person"}
    # Surface order is not part of the contract (the merge across queue + twin collects in no
    # fixed order, and the matcher treats surfaces as a set).
    assert sorted(ann["surfaces"]) == sorted([
        _surface("Ann", role="sister"),
        _surface("Ann Kin"),
    ])
    bob = by_uuid[ids["bob"]]
    assert bob["name"] == "Bob Kin"
    assert bob["entity_kind"] is None
    assert bob["labels"] == ["Entity"]
    assert bob["surfaces"] == [_surface("Bob")]

    for excluded in ("candidate", "gone", "retired", "other_ns", "unrelated_entity"):
        assert ids[excluded] not in by_uuid, excluded


def _candidate_write(*, candidate_uuid: str, namespace: str, subject_uuid: str) -> Any:
    """The shared candidate write for one structured row, as the approval path builds it."""

    return build_candidate_write(
        candidate_uuid=candidate_uuid,
        namespace=namespace,
        structured=parse_structured_candidate(
            {
                "entity_uuid": subject_uuid,
                "rows": [
                    {
                        "attribute": _ATTRIBUTE,
                        "value_kind": "count",
                        "unit": "",
                        "operation": "absolute",
                        "scope": "",
                        "value": _VALUE,
                        "at": _T2,
                        "quote": _QUOTE,
                    }
                ],
            }
        ),
        subject_uuid=subject_uuid,
        subject_display="Apollo Service",
        tier=_TIER,
        fallback_valid_at=_T1,
        learned_at=_T2,
    )


def _turn_evidence_count(store: Any, candidate_uuid: str) -> int:
    """The candidate's TurnEvidence (``session_id = 'candidate:<uuid>'``; it carries no tag)."""

    return _count(
        store,
        "MATCH (te:TurnEvidence {session_id: $sid}) RETURN count(te) AS c",
        sid=f"candidate:{candidate_uuid}",
    )


@pytest.mark.online
def test_write_approved_candidate_fences_a_marked_extra_source(
    store: Any, mention_graph: dict[str, str]
) -> None:
    """Fails if an ErasureMarker on an extra source does not fence the approval write."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = mention_graph["tag"]
    subject = mention_graph["subject"]
    epoch = read_copy_epoch(store, _NAMESPACE)

    marked_episode = str(uuidlib.uuid4())
    store.execute(
        "CREATE (:ErasureMarker {namespace_key: $ns, subject_uuid: $s, op_id: $op, "
        "test_tag: $t})",
        params={
            "ns": _NAMESPACE, "s": marked_episode, "op": f"{tag}-op", "t": tag,
        },
    )
    fenced_candidate = str(uuidlib.uuid4())
    _seed_candidate(
        store,
        tag,
        candidate_uuid=fenced_candidate,
        namespace=_NAMESPACE,
        approval_token=f"{tag}-fenced-token",
        approval_state="binding",
        approval_subject_uuid=subject,
        approval_erasure_epoch=epoch,
        approval_started_at=_STARTED_AT,
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )
    fenced = adapter.write_approved_candidate(
        candidate_uuid=fenced_candidate,
        approval_token=f"{tag}-fenced-token",
        namespace=_NAMESPACE,
        subject_uuid=subject,
        write=_candidate_write(
            candidate_uuid=fenced_candidate, namespace=_NAMESPACE, subject_uuid=subject
        ),
        read_epoch=epoch,
        extra_source_uuids=[marked_episode],
    )
    assert fenced == {"status": "fenced", "reason": "source_marked"}
    assert _turn_evidence_count(store, fenced_candidate) == 0
    assert _candidate_state(store, fenced_candidate)["approval_state"] == "binding"

    unmarked_episode = str(uuidlib.uuid4())
    written_candidate = str(uuidlib.uuid4())
    _seed_candidate(
        store,
        tag,
        candidate_uuid=written_candidate,
        namespace=_NAMESPACE,
        approval_token=f"{tag}-written-token",
        approval_state="binding",
        approval_subject_uuid=subject,
        approval_erasure_epoch=epoch,
        approval_started_at=_STARTED_AT,
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )
    written = adapter.write_approved_candidate(
        candidate_uuid=written_candidate,
        approval_token=f"{tag}-written-token",
        namespace=_NAMESPACE,
        subject_uuid=subject,
        write=_candidate_write(
            candidate_uuid=written_candidate, namespace=_NAMESPACE, subject_uuid=subject
        ),
        read_epoch=epoch,
        extra_source_uuids=[unmarked_episode],
    )
    assert written["status"] == "written", written
    assert _turn_evidence_count(store, written_candidate) == 1
    assert _candidate_state(store, written_candidate)["approval_state"] == "done"
    store.execute(
        "MATCH (te:TurnEvidence {session_id: $sid}) DETACH DELETE te",
        params={"sid": f"candidate:{written_candidate}"},
    )


@pytest.mark.online
def test_bind_candidate_subject_race_binds_once(
    store: Any, mention_graph: dict[str, str]
) -> None:
    """Fails if two threads binding the same token both win, or the state is not ``binding``."""

    if _is_falkor(store):
        pytest.skip("the bind race is a Neo4j write-lock property")

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = mention_graph["tag"]
    subject = mention_graph["subject"]
    candidate = str(uuidlib.uuid4())
    token = f"{tag}-race-token"
    _seed_candidate(
        store,
        tag,
        candidate_uuid=candidate,
        namespace=_NAMESPACE,
        approval_token=token,
        approval_state="ingesting",
        approval_subject_uuid=None,
        approval_erasure_epoch=0,
        approval_started_at=_STARTED_AT,
        approval_episode_uuid=None,
        structured_json=_structured_json(subject),
    )

    barrier = threading.Barrier(2)
    results: list[dict[str, Any] | None] = [None, None]
    errors: list[BaseException] = []

    def bind(slot: int) -> None:
        try:
            barrier.wait(timeout=30)
            results[slot] = adapter.bind_candidate_subject(
                uuid=candidate, namespace=_NAMESPACE, token=token, subject_uuid=subject
            )
        except Exception as exc:  # surfaced by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=bind, args=(slot,)) for slot in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not errors, errors
    winners = [result for result in results if result is not None]
    assert len(winners) == 1, results
    assert winners[0]["approval_state"] == "binding"
    assert winners[0]["approval_subject_uuid"] == subject
    state = _candidate_state(store, candidate)
    assert state["approval_state"] == "binding"
    assert state["approval_subject_uuid"] == subject


@pytest.mark.online
def test_claim_ingest_stamps_the_epoch_and_keeps_only_the_named_episode(
    store: Any, mention_graph: dict[str, str]
) -> None:
    """Fails if a claim resumes an episode the caller did not vouch for, or a stale epoch."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = mention_graph["tag"]
    namespace = tag
    _set_fence_epoch(store, namespace, 7)
    store.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) SET f.test_tag = $t",
        params={"ns": namespace, "t": tag},
    )
    for keep, expected in (("ep-old", "ep-old"), ("ep-other", None), (None, None)):
        candidate = str(uuidlib.uuid4())
        _seed_candidate(
            store, tag, candidate_uuid=candidate, namespace=namespace, approval_token="",
            approval_state="failed", approval_episode_uuid="ep-old",
            structured_json=_structured_json(mention_graph["subject"]),
        )
        claimed = adapter.claim_candidate_ingest(
            uuid=candidate, namespace=namespace, token=f"{tag}-{keep}", tier=_TIER,
            started_at=_STARTED_AT, keep_episode_uuid=keep,
        )
        assert claimed is not None
        assert claimed["approval_episode_uuid"] == expected
        assert claimed["approval_erasure_epoch"] == 7


@pytest.mark.online
def test_an_episode_copied_from_a_candidate_is_refused_after_the_epoch_moves(
    store: Any, mention_graph: dict[str, str]
) -> None:
    """Fails if an erase between the claim and the evidence copy does not refuse the copy."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = mention_graph["tag"]
    _set_fence_epoch(store, tag, 4)
    store.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) SET f.test_tag = $t",
        params={"ns": tag, "t": tag},
    )

    def create(epoch: int) -> str:
        episode = str(uuidlib.uuid4())
        adapter.create_pending_episode(
            episode_uuid=episode, name="evidence", content=_QUOTE, session_id="s", user_id="u",
            source="candidate-approval", source_confidence=0.5, namespace=tag,
            copy_source=CopySource(
                erasure_epoch=epoch, source_uuids=(mention_graph["candidate"],)
            ),
        )
        return episode

    count = "MATCH (e:Episodic {uuid: $u}) RETURN count(e) AS c"
    try:
        written = create(4)
        assert _count(store, count, u=written) == 1
        with pytest.raises(CopyFenced):
            create(3)
        assert _count(
            store, "MATCH (e:Episodic {namespace: $ns}) RETURN count(e) AS c", ns=tag
        ) == 1
    finally:
        store.execute(
            "MATCH (e:Episodic {namespace: $ns}) DETACH DELETE e", params={"ns": tag}
        )


@pytest.mark.online
def test_the_stuck_page_rotates_past_candidates_that_cannot_advance(
    store: Any, mention_graph: dict[str, str]
) -> None:
    """Fails if the oldest waiting candidate is listed again before the others were checked."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = mention_graph["tag"]
    # Far older than anything another test seeds, so these two lead the shared page.
    waiting = {}
    for started_at in ("1990-01-01T00:00:00+00:00", "1990-01-02T00:00:00+00:00"):
        waiting[started_at] = str(uuidlib.uuid4())
        _seed_candidate(
            store, tag, candidate_uuid=waiting[started_at], namespace=_NAMESPACE,
            approval_token=f"{tag}-{started_at}", approval_state="ingesting",
            approval_started_at=started_at,
            structured_json=_structured_json(mention_graph["subject"]),
        )
    cutoff = "2023-03-01T00:00:00+00:00"
    first = adapter.list_stuck_candidate_approvals(binding_older_than=cutoff, limit=1)
    second = adapter.list_stuck_candidate_approvals(binding_older_than=cutoff, limit=1)
    assert [row["uuid"] for row in first + second] == list(waiting.values())
