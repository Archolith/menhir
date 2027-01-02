"""Mention-form candidate approval through ``CandidateService``, on BOTH engines (spec ``spec-e3c2.md``).

Drives the production entry points (``CandidateService.approve`` / ``reject``) over a REAL
``MemoryGraphAdapter``. Counterexamples covered: 1 (happy path), 2 (retry replay), 3 (episode erased
while ingesting), 4 (erased after bind, before write), 5 (ambiguous / none), 6 (reject from
``failed``; the reject+approve race on Neo4j only), 7 (crash in ``rejecting``), 8 (timeout),
11 (namespace), 12 (crash between enqueue and storing the episode uuid) and 14 (surfaces off).
Not covered here: 9 and 10 (scheduler job, bind race: later units) and 13.

The ingest service is a FAKE (``_LiveIngest``): it creates the queue ``:Episodic`` node by DIRECT
Cypher seed (not through ``create_pending_episode``), idempotent on ``idempotency_key`` (the key is
stored on the node, so a second fake instance replays the same episode, as the real intake does).
READY is simulated by ``_make_ready``: the queue node gets ``processing_state='READY'`` and a
``resolved_episode_uuid`` twin carrying the MENTIONS edges. Erasure uses the REAL
``ErasureCoordinator`` over a tmp SQLite journal.

Live test (``@pytest.mark.online``): run against the stood-up test instances. These tests were
written without a live database in reach and have not been run. All names are invented.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import uuid as uuidlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.services.candidate_service import CandidateService
from menhir.services.erasure_coordinator import ErasureCoordinator

pytestmark = pytest.mark.online

_T2 = "2023-05-20T00:00:00+00:00"
_QUOTE = "Apollo Service seats 6"
_MENTION = "Apollo Service"
_NAMESPACE = "default"


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "candidate-mention-service.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def tag(store: Any) -> Iterator[str]:
    value = f"test-mention-svc-{uuidlib.uuid4()}"
    yield value
    store.execute("MATCH (n) WHERE n.test_tag = $t DETACH DELETE n", params={"t": value})


def _is_falkor(store: Any) -> bool:
    from menhir.infrastructure.falkor import FalkorLiteRepository

    return isinstance(store, FalkorLiteRepository)


def _count(store: Any, cypher: str, **params: Any) -> int:
    rows = store.execute(cypher, params=params)
    return int(rows[0]["c"]) if rows else 0


# --------------------------------------------------------------------------- seeds


def _seed_entity(store: Any, tag: str, namespace: str = _NAMESPACE, name: str = _MENTION) -> str:
    uuid = str(uuidlib.uuid4())
    store.execute(
        """
        CREATE (n:Entity {uuid:$u, name:$name, test_tag:$t, namespace:$ns, group_id:$ns,
                          freshness:'ACTIVE', scope:'PERSISTENT'})
        """,
        params={"u": uuid, "t": tag, "ns": namespace, "name": name},
    )
    return uuid


def _structured_json(relation: str | None = None, mention: str = _MENTION) -> str:
    payload: dict[str, Any] = {
        "mention": mention,
        "kind": "Service",
        "rows": [
            {
                "attribute": "seats", "value_kind": "count", "unit": "", "operation": "absolute",
                "scope": "", "value": 6, "at": _T2, "quote": _QUOTE,
            }
        ],
    }
    if relation is not None:
        payload["relation"] = relation
    return json.dumps(payload)


def _seed_candidate(
    store: Any,
    tag: str,
    *,
    namespace: str = _NAMESPACE,
    state: str = "pending",
    token: str | None = None,
    attempts: int | None = None,
    episode_uuid: str | None = None,
    subject_uuid: str | None = None,
    started_at: str | None = None,
    structured_json: str | None = None,
) -> str:
    uuid = f"{tag}-cand-{uuidlib.uuid4().hex[:8]}"
    store.execute(
        """
        CREATE (c:Entity {uuid:$c, name:'Apollo Service seats', test_tag:$t, namespace:$ns,
                          group_id:$ns, freshness:'ACTIVE', scope:'CANDIDATE',
                          candidate_structured:$structured, approval_state:$state,
                          approval_token:$token, approval_tier:'user', approval_attempts:$attempts,
                          approval_episode_uuid:$episode, approval_subject_uuid:$subject,
                          approval_erasure_epoch:0, approval_started_at:$started_at})
        """,
        params={
            "c": uuid, "t": tag, "ns": namespace, "structured": structured_json or _structured_json(),
            "state": state, "token": token, "attempts": attempts, "episode": episode_uuid,
            "subject": subject_uuid, "started_at": started_at,
        },
    )
    return uuid


def _seed_episode(
    store: Any, tag: str, *, namespace: str = _NAMESPACE, state: str = "PENDING",
    key: str | None = None,
) -> str:
    uuid = str(uuidlib.uuid4())
    store.execute(
        """
        CREATE (e:Episodic {uuid:$u, name:'evidence', test_tag:$t, namespace:$ns, group_id:$ns,
                            processing_state:$state, content:$quote, source:'candidate-approval',
                            idempotency_key:$key, created_at:$t2, valid_at:$t2})
        """,
        params={"u": uuid, "t": tag, "ns": namespace, "state": state, "quote": _QUOTE,
                "key": key, "t2": _T2},
    )
    return uuid


def _surface(name: str, role: str | None = None) -> str:
    payload: dict[str, str] = {"k": "service", "s": name}
    if role is not None:
        payload["r"] = role
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _make_ready(
    store: Any, tag: str, episode_uuid: str, entity_uuids: list[str], *, surfaces: bool = False
) -> str:
    """Mark the queue episode READY with a twin that MENTIONS ``entity_uuids``; returns the twin."""
    twin = str(uuidlib.uuid4())
    store.execute(
        "MATCH (e:Episodic {uuid:$e}) SET e.processing_state='READY', e.resolved_episode_uuid=$twin "
        "CREATE (:Episodic {uuid:$twin, name:'twin', test_tag:$t, namespace:e.namespace, "
        "group_id:e.group_id, created_at:$t2, valid_at:$t2})",
        params={"e": episode_uuid, "twin": twin, "t": tag, "t2": _T2},
    )
    for entity in entity_uuids:
        store.execute(
            "MATCH (g:Episodic {uuid:$twin}), (n:Entity {uuid:$n}) "
            "CREATE (g)-[:MENTIONS {surfaces:$surf}]->(n)",
            params={"twin": twin, "n": entity, "surf": [_surface(_MENTION)] if surfaces else []},
        )
    return twin


# --------------------------------------------------------------------------- service plumbing


class _LiveIngest:
    """Fake ingest service: seeds the queue :Episodic node, idempotent on ``idempotency_key``."""

    def __init__(self, store: Any, tag: str) -> None:
        self.store = store
        self.tag = tag
        self.calls = 0

    def enrichment_enabled(self) -> bool:
        return True

    async def queue_episode_for_enrichment(
        self, episode: str, session: Any, source: str, *, namespace: str | None = None,
        idempotency_key: str | None = None, **_: Any,
    ) -> Any:
        self.calls += 1
        rows = self.store.execute(
            "MATCH (e:Episodic {idempotency_key:$k}) RETURN e.uuid AS uuid",
            params={"k": idempotency_key},
        )
        if rows:
            return SimpleNamespace(status="queued", episode_id=rows[0]["uuid"])
        uuid = _seed_episode(
            self.store, self.tag, namespace=namespace or _NAMESPACE, key=idempotency_key
        )
        return SimpleNamespace(status="queued", episode_id=uuid)


class _Lifecycle:
    graphiti_client = None


def _service(store: Any, tag: str, tmp_path: Path, *, ingest: Any = None) -> CandidateService:
    adapter = MemoryGraphAdapter(store)
    db = tmp_path / "erasure.sqlite"
    coordinator = ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )
    return CandidateService(
        graph_adapter=adapter, lifecycle_service=_Lifecycle(),  # type: ignore[arg-type]
        ingest_service=ingest if ingest is not None else _LiveIngest(store, tag),
        erasure_coordinator=coordinator,
    )


def _approve(service: CandidateService, uuid: str, namespace: str | None = _NAMESPACE) -> dict[str, Any]:
    return asyncio.run(service.approve(uuid, namespace=namespace, evidence_tier="user"))


def _reject(service: CandidateService, uuid: str, namespace: str | None = _NAMESPACE) -> dict[str, Any]:
    return asyncio.run(service.reject(uuid, namespace=namespace))


def _state(store: Any, uuid: str) -> dict[str, Any]:
    rows = store.execute(
        "MATCH (c:Entity {uuid:$c}) RETURN c.scope AS scope, c.approval_state AS approval_state, "
        "c.approval_error AS approval_error, c.approval_episode_uuid AS episode, "
        "c.approval_attempts AS attempts, c.approval_subject_uuid AS subject",
        params={"c": uuid},
    )
    assert rows, uuid
    return dict(rows[0])


def _exists(store: Any, label: str, uuid: str) -> bool:
    return _count(store, f"MATCH (n:{label} {{uuid:$u}}) RETURN count(n) AS c", u=uuid) > 0


def _episode_count(store: Any, tag: str) -> int:
    return _count(
        store,
        "MATCH (e:Episodic {source:'candidate-approval', test_tag:$t}) RETURN count(e) AS c",
        t=tag,
    )


def _rows_on(store: Any, subject: str) -> int:
    return _count(
        store,
        "MATCH (n:Entity {uuid:$s})-[:HAS_ASSERTION]->(a:TypedAssertion) RETURN count(a) AS c",
        s=subject,
    )


def _episode_erased(store: Any, uuid: str) -> bool:
    marked = _count(
        store, "MATCH (m:ErasureMarker {subject_uuid:$u}) RETURN count(m) AS c", u=uuid
    ) > 0
    return marked or not _exists(store, "Episodic", uuid)


# --------------------------------------------------------------------------- 1, 2: happy path, replay


def test_happy_path_enqueues_then_binds_and_writes(store: Any, tag: str, tmp_path: Path) -> None:
    subject = _seed_entity(store, tag)
    cand = _seed_candidate(store, tag)
    service = _service(store, tag, tmp_path)

    first = _approve(service, cand)
    assert first["status"] == "approval_in_progress"
    assert first["phase"] == "ingesting"
    episode = _state(store, cand)["episode"]
    assert episode

    _make_ready(store, tag, episode, [subject])
    done = _approve(service, cand)

    assert done["status"] == "approved", done
    assert done["subject_uuid"] == subject
    assert _state(store, cand)["approval_state"] == "done"
    assert _rows_on(store, subject) >= 1


def test_retry_replay_keeps_one_evidence_episode(store: Any, tag: str, tmp_path: Path) -> None:
    _seed_entity(store, tag)
    cand = _seed_candidate(store, tag)
    service = _service(store, tag, tmp_path)

    _approve(service, cand)
    first = _state(store, cand)["episode"]
    again = _approve(service, cand)

    assert again["status"] == "approval_in_progress"
    assert _state(store, cand)["episode"] == first
    assert _episode_count(store, tag) == 1


# --------------------------------------------------------------------------- 3, 4: erased episode


def test_episode_erased_while_ingesting_fails_then_a_new_episode_is_enqueued(
    store: Any, tag: str, tmp_path: Path
) -> None:
    _seed_entity(store, tag)
    cand = _seed_candidate(store, tag)
    service = _service(store, tag, tmp_path)
    _approve(service, cand)
    old = _state(store, cand)["episode"]

    store.execute("MATCH (e:Episodic {uuid:$u}) DETACH DELETE e", params={"u": old})
    failed = _approve(service, cand)
    assert failed == {"status": "failed", "uuid": cand, "reason": "episode_failed"}

    retry = _approve(service, cand)
    assert retry["status"] == "approval_in_progress"
    new = _state(store, cand)["episode"]
    assert new and new != old
    assert _state(store, cand)["attempts"] == 2


def test_episode_erased_after_bind_fences_the_write(store: Any, tag: str, tmp_path: Path) -> None:
    subject = _seed_entity(store, tag)
    episode = _seed_episode(store, tag, state="READY")
    cand = _seed_candidate(
        store, tag, state="binding", token="tok", attempts=1, episode_uuid=episode,
        subject_uuid=subject, started_at=datetime.now(UTC).isoformat(),
    )
    store.execute(
        "CREATE (:ErasureMarker {namespace_key:$ns, subject_uuid:$s, op_id:$op, test_tag:$t})",
        params={"ns": _NAMESPACE, "s": episode, "op": f"{tag}-op", "t": tag},
    )
    result = _approve(_service(store, tag, tmp_path), cand)

    assert result["status"] == "failed"
    assert str(result["reason"]).startswith("fenced:")
    assert _state(store, cand)["approval_state"] == "failed"
    assert _rows_on(store, subject) == 0


# --------------------------------------------------------------------------- 5: ambiguous / none


def test_two_matching_entities_are_ambiguous(store: Any, tag: str, tmp_path: Path) -> None:
    a = _seed_entity(store, tag)
    b = _seed_entity(store, tag)
    episode = _seed_episode(store, tag)
    cand = _seed_candidate(
        store, tag, state="ingesting", token="tok", attempts=1, episode_uuid=episode,
        started_at=datetime.now(UTC).isoformat(),
    )
    _make_ready(store, tag, episode, [a, b])
    result = _approve(_service(store, tag, tmp_path), cand)
    assert result == {"status": "failed", "uuid": cand, "reason": "subject_ambiguous"}


def test_no_matching_entity_is_subject_not_found(store: Any, tag: str, tmp_path: Path) -> None:
    other = _seed_entity(store, tag, name="Somebody Else")
    episode = _seed_episode(store, tag)
    cand = _seed_candidate(
        store, tag, state="ingesting", token="tok", attempts=1, episode_uuid=episode,
        started_at=datetime.now(UTC).isoformat(),
    )
    _make_ready(store, tag, episode, [other])
    result = _approve(_service(store, tag, tmp_path), cand)
    assert result == {"status": "failed", "uuid": cand, "reason": "subject_not_found"}


# --------------------------------------------------------------------------- 6, 7: reject


def test_reject_from_failed_erases_the_episode_and_deletes_the_candidate(
    store: Any, tag: str, tmp_path: Path
) -> None:
    episode = _seed_episode(store, tag)
    cand = _seed_candidate(store, tag, state="failed", token="tok", attempts=1, episode_uuid=episode)

    result = _reject(_service(store, tag, tmp_path), cand)

    assert result["status"] == "rejected", result
    assert not _exists(store, "Entity", cand)
    assert _episode_erased(store, episode)


def test_reject_and_approve_race_has_exactly_one_winner(store: Any, tag: str, tmp_path: Path) -> None:
    if _is_falkor(store):
        pytest.skip("the review lock race is a Neo4j property")
    _seed_entity(store, tag)
    episode = _seed_episode(store, tag)
    cand = _seed_candidate(store, tag, state="failed", token="tok", attempts=1, episode_uuid=episode)
    service = _service(store, tag, tmp_path)
    results: dict[str, Any] = {}

    def run(name: str, fn: Any) -> None:
        results[name] = fn(service, cand)

    threads = [
        threading.Thread(target=run, args=("reject", _reject)),
        threading.Thread(target=run, args=("approve", _approve)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    if not _exists(store, "Entity", cand):
        assert results["reject"]["status"] == "rejected"
        assert _episode_erased(store, episode)
    else:
        assert results["reject"]["status"] != "rejected"
        assert not _episode_erased(store, episode)


def test_crash_in_rejecting_resumes_and_approve_reports_progress(
    store: Any, tag: str, tmp_path: Path
) -> None:
    episode = _seed_episode(store, tag)
    cand = _seed_candidate(
        store, tag, state="rejecting", token="tok", attempts=1, episode_uuid=episode
    )
    service = _service(store, tag, tmp_path)

    progress = _approve(service, cand)
    assert progress == {
        "status": "approval_in_progress", "uuid": cand, "phase": "rejecting",
    }

    result = _reject(service, cand)
    assert result["status"] == "rejected", result
    assert not _exists(store, "Entity", cand)
    assert _episode_erased(store, episode)


# --------------------------------------------------------------------------- 8: timeout


def test_ingesting_past_24h_with_a_pending_episode_times_out(
    store: Any, tag: str, tmp_path: Path
) -> None:
    episode = _seed_episode(store, tag)
    cand = _seed_candidate(
        store, tag, state="ingesting", token="tok", attempts=1, episode_uuid=episode,
        started_at=(datetime.now(UTC) - timedelta(hours=25)).isoformat(),
    )
    result = _approve(_service(store, tag, tmp_path), cand)
    assert result == {"status": "failed", "uuid": cand, "reason": "episode_timeout"}


# --------------------------------------------------------------------------- 11: namespace


def test_candidate_namespace_is_used_when_the_caller_passes_none(
    store: Any, tag: str, tmp_path: Path
) -> None:
    subject = _seed_entity(store, tag, namespace="ns-b")
    cand = _seed_candidate(store, tag, namespace="ns-b")
    service = _service(store, tag, tmp_path)

    _approve(service, cand, namespace=None)
    episode = _state(store, cand)["episode"]
    assert _count(
        store, "MATCH (e:Episodic {uuid:$u, namespace:'ns-b'}) RETURN count(e) AS c", u=episode
    ) == 1
    _make_ready(store, tag, episode, [subject])
    done = _approve(service, cand, namespace=None)

    assert done["status"] == "approved", done
    assert _rows_on(store, subject) >= 1
    assert _count(
        store,
        "MATCH (te:TurnEvidence {session_id:$sid}) WHERE te.namespace = 'ns-b' "
        "RETURN count(te) AS c",
        sid=f"candidate:{cand}",
    ) >= 1


def test_a_subject_in_another_namespace_is_not_bound(store: Any, tag: str, tmp_path: Path) -> None:
    foreign = _seed_entity(store, tag, namespace="ns-a")
    episode = _seed_episode(store, tag, namespace="ns-b")
    cand = _seed_candidate(
        store, tag, namespace="ns-b", state="ingesting", token="tok", attempts=1,
        episode_uuid=episode, started_at=datetime.now(UTC).isoformat(),
    )
    _make_ready(store, tag, episode, [foreign])
    result = _approve(_service(store, tag, tmp_path), cand, namespace=None)

    assert result["status"] == "failed"
    assert result["reason"] in ("subject_not_found", "subject_unavailable")
    assert _rows_on(store, foreign) == 0


# --------------------------------------------------------------------------- 12: crash after enqueue


def test_crash_between_enqueue_and_storing_the_episode_replays_the_same_key(
    store: Any, tag: str, tmp_path: Path
) -> None:
    _seed_entity(store, tag)
    # The enqueue happened (node exists under the attempt-1 key) but the uuid was never stored.
    cand = _seed_candidate(
        store, tag, state="ingesting", token="tok", attempts=1, episode_uuid=None,
        started_at=datetime.now(UTC).isoformat(),
    )
    existing = _seed_episode(store, tag, key=f"candidate-approval:{cand}:1")

    result = _approve(_service(store, tag, tmp_path), cand)

    assert result["status"] == "approval_in_progress"
    assert _state(store, cand)["episode"] == existing
    assert _episode_count(store, tag) == 1


# --------------------------------------------------------------------------- 14: surfaces off


def test_name_only_match_binds_with_surfaces_off(store: Any, tag: str, tmp_path: Path) -> None:
    subject = _seed_entity(store, tag)
    episode = _seed_episode(store, tag)
    cand = _seed_candidate(
        store, tag, state="ingesting", token="tok", attempts=1, episode_uuid=episode,
        started_at=datetime.now(UTC).isoformat(),
    )
    _make_ready(store, tag, episode, [subject], surfaces=False)
    result = _approve(_service(store, tag, tmp_path), cand)
    assert result["status"] == "approved", result
    assert result["subject_uuid"] == subject


def test_relation_only_candidate_is_not_found_with_surfaces_off(
    store: Any, tag: str, tmp_path: Path
) -> None:
    entity = _seed_entity(store, tag, name="Apollo Service")
    episode = _seed_episode(store, tag)
    cand = _seed_candidate(
        store, tag, state="ingesting", token="tok", attempts=1, episode_uuid=episode,
        started_at=datetime.now(UTC).isoformat(),
        structured_json=_structured_json(relation="brother", mention="my brother"),
    )
    _make_ready(store, tag, episode, [entity], surfaces=False)
    result = _approve(_service(store, tag, tmp_path), cand)
    assert result == {"status": "failed", "uuid": cand, "reason": "subject_not_found"}


# ------------------------------------------------------------- #1973: approved assertions embedded

_DIM = 8
_EMBED_VERSION = "candidate-mention-test-v1"


def _fixed_vector(text: str) -> list[float]:
    """The deterministic vector of one exact text: a fixed, unit-length ``_DIM``-float vector."""

    digest = hashlib.sha256(text.encode("utf-8")).digest()
    raw = [digest[index] / 255.0 for index in range(_DIM)]
    norm = sum(value * value for value in raw) ** 0.5 or 1.0
    return [round(value / norm, 6) for value in raw]


class _FixedEmbedder:
    """A deterministic embedder: each exact text maps to its one fixed vector."""

    def __init__(self) -> None:
        self.embedded: list[str] = []

    async def embed_query(self, text: str) -> list[float]:
        self.embedded.append(text)
        return _fixed_vector(text)


class _EmbeddingLifecycle:
    """A ``LifecycleService`` stand-in carrying the fake client the vector fill embeds through."""

    def __init__(self, client: object) -> None:
        self.graphiti_client = client


def _history_values(store: Any, subject_uuid: str) -> list[float]:
    """The values the subject's current scalar_history Views hold, in entry order."""

    rows = store.execute(
        "MATCH (v:Entity {view_kind:'scalar_history', view_subject_uuid:$s})"
        "-[e:HISTORY_ENTRY]->(a:TypedAssertion) "
        "WHERE coalesce(v.view_current, true) "
        "RETURN a.value AS value ORDER BY e.ordinal",
        params={"s": subject_uuid},
    )
    return [float(str(row["value"])) for row in rows]


def test_mention_approval_embeds_its_founded_assertions_and_builds_history(
    store: Any, tag: str, tmp_path: Path
) -> None:
    """Fails if a mention-form approval leaves its founded row unembedded or unprojected."""

    subject = _seed_entity(store, tag)
    cand = _seed_candidate(store, tag)
    adapter = MemoryGraphAdapter(store, scalar_history_enabled=True)
    db = tmp_path / "mention-embed.sqlite"
    embedder = _FixedEmbedder()
    service = CandidateService(
        graph_adapter=adapter,
        lifecycle_service=_EmbeddingLifecycle(embedder),
        ingest_service=_LiveIngest(store, tag),
        erasure_coordinator=ErasureCoordinator(
            graph_adapter=adapter,
            journal=GraphOperationsJournal(db_path=db),
            subjects=ErasureSubjectStore(db_path=db),
        ),
        assertion_embed_version=_EMBED_VERSION,
    )

    first = _approve(service, cand)
    assert first["status"] == "approval_in_progress", first
    _make_ready(store, tag, _state(store, cand)["episode"], [subject])
    done = _approve(service, cand)

    assert done["status"] == "approved", done
    assert done["assertion_ids"], done
    assert _QUOTE in embedder.embedded
    hits = adapter.search_assertion_embeddings(
        _fixed_vector(_QUOTE), limit=10, namespaces=[_NAMESPACE]
    )
    found = [hit for hit in hits if hit["assertion_id"] in done["assertion_ids"]]
    assert found, hits
    assert found[0]["stated_span"] == _QUOTE
    assert _history_values(store, subject) == [6]
