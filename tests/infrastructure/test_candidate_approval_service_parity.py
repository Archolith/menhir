"""The structured-candidate approval saga through ``CandidateService.approve``, on BOTH engines.

``tests/infrastructure/test_candidate_approval_backend_parity.py`` drives the repository statements
directly; this file drives the same saga through the production service entry point
(``CandidateService.approve`` -> ``approve_structured_candidate``) and asserts the service outcomes
of spec ``spec-e3c1.md`` on Neo4j and FalkorDBLite: a happy path writes the rows and marks the
candidate ``done``; an epoch bumped after the claim fences the write and a second approve re-claims
at the new epoch; a subject deleted after the claim fails with ``subject_unavailable``; a crashed
claim is resumed by the next approve and writes once; a resumed claim keeps the STORED tier; a
``done`` candidate with rows still ``projection_pending`` is cleared by a re-approve; and a
namespace with no fence node approves at epoch 0.

The fixtures and helpers are copied from the backend-parity file rather than imported. It is a live
test (``@pytest.mark.online``): run it against the stood-up test instances, not in CI's offline
selection. All names are invented.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.typed_assertion import TypedAssertion
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import read_copy_epoch
from menhir.services.candidate_service import CandidateService
from menhir.services.recall_service import RecallService
from menhir.services.scalar_state_service import ScalarStateService
from menhir.services.scheduler_tasks_candidates import advance_candidate_approvals
from menhir.services.scoring_service import ScoringService

pytestmark = pytest.mark.online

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

    repo = FalkorLiteRepository(tmp_path / "candidate-approval-service.rdb")
    try:
        yield repo
    finally:
        repo.close()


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
    approval_tier: str | None = None,
    approval_started_at: str | None = None,
    structured_json: str | None = None,
) -> None:
    store.execute(
        """
        CREATE (c:Entity {uuid:$c, name:'Apollo Service seats', test_tag:$t, namespace:$ns,
                          group_id:$ns, freshness:'ACTIVE', scope:'CANDIDATE',
                          candidate_structured:$structured,
                          approval_state:$state, approval_token:$token,
                          approval_subject_uuid:$subject, approval_erasure_epoch:$epoch,
                          approval_tier:$tier, approval_started_at:$started_at})
        """,
        params={
            "c": candidate_uuid, "t": tag, "ns": namespace,
            "structured": structured_json,
            "state": approval_state, "token": approval_token,
            "subject": approval_subject_uuid, "epoch": approval_erasure_epoch,
            "tier": approval_tier, "started_at": approval_started_at,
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


def _claim(
    adapter: MemoryGraphAdapter,
    *,
    candidate_uuid: str,
    namespace: str,
    subject_uuid: str,
    token: str,
    tier: str = _TIER,
) -> dict[str, Any] | None:
    return adapter.claim_candidate_approval(
        uuid=candidate_uuid,
        namespace=namespace,
        subject_uuid=subject_uuid,
        token=token,
        tier=tier,
        started_at=_STARTED_AT,
    )


def _candidate_state(store: Any, candidate_uuid: str) -> dict[str, Any]:
    rows = store.execute(
        "MATCH (c:Entity {uuid: $c}) RETURN c.scope AS scope, c.freshness AS freshness, "
        "c.approval_state AS approval_state, c.approval_token AS approval_token, "
        "c.approval_subject_uuid AS approval_subject_uuid, "
        "c.approval_erasure_epoch AS approval_erasure_epoch, "
        "c.approval_attempts AS approval_attempts, c.approval_error AS approval_error",
        params={"c": candidate_uuid},
    )
    assert rows, candidate_uuid
    return dict(rows[0])


def _assertion_count(store: Any, tag: str) -> int:
    return _count(
        store,
        "MATCH (a:TypedAssertion) WHERE a.metadata CONTAINS $t RETURN count(a) AS c",
        t=tag,
    )


def _subject_assertion_count(store: Any, subject_uuid: str) -> int:
    return _count(
        store,
        "MATCH (n:Entity {uuid: $s})-[:HAS_ASSERTION]->(a:TypedAssertion) RETURN count(a) AS c",
        s=subject_uuid,
    )


def _pending_assertion_count(store: Any, subject_uuid: str) -> int:
    return _count(
        store,
        "MATCH (a:TypedAssertion) WHERE a.subject_uuid = $s "
        "AND coalesce(a.projection_pending, false) = true RETURN count(a) AS c",
        s=subject_uuid,
    )


def _assertion_tiers(store: Any, subject_uuid: str) -> list[str]:
    rows = store.execute(
        "MATCH (a:TypedAssertion) WHERE a.subject_uuid = $s RETURN a.evidence_tier AS tier",
        params={"s": subject_uuid},
    )
    return [str(row["tier"]) for row in rows]


def _set_fence_epoch(store: Any, namespace: str, epoch: int) -> None:
    store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "SET f.erasure_epoch = $epoch, f.generation = coalesce(f.generation, 0), "
        "f.erasing_ops = coalesce(f.erasing_ops, [])",
        params={"ns": namespace, "epoch": epoch},
    )


class _UnusedLifecycle:
    """A minimal ``LifecycleService`` stand-in: the structured path never calls it.

    Only the plain promote path uses ``lifecycle_service`` (the name embed and the contradiction
    check), so a structured approve must never reach this object.
    """

    graphiti_client = None

    async def _check_contradictions_batch(self, entries: list[dict[str, Any]], **_kw: Any) -> int:
        raise AssertionError("the structured approve path must not run the contradiction check")


def _approve(
    adapter: MemoryGraphAdapter,
    candidate_uuid: str,
    *,
    namespace: str,
    evidence_tier: str = "agent",
) -> dict[str, Any]:
    """Drive the production service entry point on the structured path.

    ``lifecycle_service`` is None: the structured path never touches it (only the plain promote
    path does, for the name embed and the contradiction check).
    """

    service = CandidateService(graph_adapter=adapter, lifecycle_service=_UnusedLifecycle())
    return asyncio.run(
        service.approve(candidate_uuid, namespace=namespace, evidence_tier=evidence_tier)
    )


def _seed_pending_candidate(
    store: Any, tag: str, *, namespace: str = _NAMESPACE
) -> dict[str, str]:
    """A subject and a pending structured candidate pointing at it."""

    ids = {
        "tag": tag,
        # entity_uuid is capped at 64 characters: a plain uuid4, the tag lives in test_tag only.
        "subject": str(uuidlib.uuid4()),
        "candidate": f"{tag}-candidate",
        "token": f"{tag}-token",
    }
    _seed_subject(store, tag, ids["subject"], namespace)
    _seed_candidate(
        store,
        tag,
        candidate_uuid=ids["candidate"],
        namespace=namespace,
        approval_token="",
        approval_state="pending",
        approval_subject_uuid=None,
        approval_erasure_epoch=0,
        structured_json=_structured_json(ids["subject"]),
    )
    return ids


def _cleanup_tag(store: Any, tag: str, candidate_uuid: str) -> None:
    _cleanup(store, tag)
    store.execute(
        "MATCH (n) WHERE n.metadata CONTAINS $t OR n.session_id = $sess "
        "DETACH DELETE n",
        params={"t": tag, "sess": "candidate:" + candidate_uuid},
    )


def test_approve_happy_path_writes_rows_and_marks_done(store: Any) -> None:
    """Fails if approve does not write the row, bind it to the subject, or mark the candidate done."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ids = _seed_pending_candidate(store, tag)
    try:
        result = _approve(adapter, ids["candidate"], namespace=_NAMESPACE)

        assert result["status"] == "approved", result
        assert result["subject_uuid"] == ids["subject"]
        assert result["assertion_ids"], result
        assert _subject_assertion_count(store, ids["subject"]) == 1
        assert _assertion_count(store, tag) == 1
        state = _candidate_state(store, ids["candidate"])
        assert state["scope"] == "CANDIDATE"
        assert state["approval_state"] == "done"
        # The projection must have run: a broken rebuild leaves projection_pending set and fails.
        assert _pending_assertion_count(store, ids["subject"]) == 0
    finally:
        _cleanup_tag(store, tag, ids["candidate"])


def test_epoch_moved_after_claim_fences_then_reclaims(store: Any) -> None:
    """Counterexample 6, service part: a fenced write fails the claim; a re-approve re-claims."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ids = _seed_pending_candidate(store, tag)
    try:
        claimed = _claim(
            adapter,
            candidate_uuid=ids["candidate"],
            namespace=_NAMESPACE,
            subject_uuid=ids["subject"],
            token=ids["token"],
        )
        assert claimed is not None
        base = claimed["approval_erasure_epoch"]

        _set_fence_epoch(store, _NAMESPACE, base + 1)
        assert read_copy_epoch(store, _NAMESPACE) == base + 1

        fenced = _approve(adapter, ids["candidate"], namespace=_NAMESPACE)
        assert fenced["status"] == "failed", fenced
        assert str(fenced["reason"]).startswith("fenced:"), fenced
        state = _candidate_state(store, ids["candidate"])
        assert state["approval_state"] == "failed"
        assert state["approval_error"] == fenced["reason"]
        assert _assertion_count(store, tag) == 0

        retried = _approve(adapter, ids["candidate"], namespace=_NAMESPACE)
        assert retried["status"] == "approved", retried
        assert retried["assertion_ids"], retried
        assert _assertion_count(store, tag) == 1
        state = _candidate_state(store, ids["candidate"])
        assert state["approval_state"] == "done"
        assert state["approval_erasure_epoch"] == base + 1
        assert state["approval_attempts"] == 2
    finally:
        _set_fence_epoch(store, _NAMESPACE, 0)
        _cleanup_tag(store, tag, ids["candidate"])


def test_subject_deleted_after_claim_fails_subject_unavailable(store: Any) -> None:
    """Counterexample 7: a subject deleted after the claim fails the approve, writing nothing."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ids = {
        "tag": tag,
        "subject": str(uuidlib.uuid4()),
        "candidate": f"{tag}-candidate",
        "token": f"{tag}-token",
    }
    _seed_subject(store, tag, ids["subject"], _NAMESPACE)
    # Seed the candidate already bound to the subject, as a claim would have left it, then delete
    # the subject: the claim is simulated rather than taken, so the subject is gone before approve.
    _seed_candidate(
        store,
        tag,
        candidate_uuid=ids["candidate"],
        namespace=_NAMESPACE,
        approval_token=ids["token"],
        approval_state="binding",
        approval_subject_uuid=ids["subject"],
        approval_erasure_epoch=0,
        approval_tier=_TIER,
        approval_started_at=_STARTED_AT,
        structured_json=_structured_json(ids["subject"]),
    )
    try:
        store.execute(
            "MATCH (n:Entity {uuid: $s}) DETACH DELETE n",
            params={"s": ids["subject"]},
        )

        result = _approve(adapter, ids["candidate"], namespace=_NAMESPACE)

        assert result == {
            "status": "failed",
            "uuid": ids["candidate"],
            "reason": "subject_unavailable",
        }, result
        state = _candidate_state(store, ids["candidate"])
        assert state["approval_state"] == "failed"
        assert state["approval_error"] == "subject_unavailable"
        assert _assertion_count(store, tag) == 0
    finally:
        _cleanup_tag(store, tag, ids["candidate"])


def test_crash_resume_writes_once_then_already_approved(store: Any) -> None:
    """Counterexample 10: a claim-only crash is resumed by approve, which writes exactly once."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ids = _seed_pending_candidate(store, tag)
    try:
        claimed = _claim(
            adapter,
            candidate_uuid=ids["candidate"],
            namespace=_NAMESPACE,
            subject_uuid=ids["subject"],
            token=ids["token"],
            tier="user",
        )
        assert claimed is not None
        assert _candidate_state(store, ids["candidate"])["approval_state"] == "binding"

        resumed = _approve(adapter, ids["candidate"], namespace=_NAMESPACE, evidence_tier="agent")
        assert resumed["status"] == "approved", resumed
        assert resumed["assertion_ids"], resumed
        rows = _assertion_count(store, tag)
        assert rows == 1

        third = _approve(adapter, ids["candidate"], namespace=_NAMESPACE, evidence_tier="agent")
        assert third["status"] == "already_approved", third
        assert _assertion_count(store, tag) == rows
        assert _candidate_state(store, ids["candidate"])["approval_state"] == "done"
    finally:
        _cleanup_tag(store, tag, ids["candidate"])


def test_resume_uses_the_stored_tier(store: Any) -> None:
    """Counterexample 11: a claim taken as 'user' resumes as 'user', not the caller's tier."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ids = _seed_pending_candidate(store, tag)
    try:
        claimed = _claim(
            adapter,
            candidate_uuid=ids["candidate"],
            namespace=_NAMESPACE,
            subject_uuid=ids["subject"],
            token=ids["token"],
            tier="user",
        )
        assert claimed is not None

        resumed = _approve(adapter, ids["candidate"], namespace=_NAMESPACE, evidence_tier="agent")
        assert resumed["status"] == "approved", resumed

        tiers = _assertion_tiers(store, ids["subject"])
        assert tiers, "the resume must have written the row"
        assert set(tiers) == {"user"}, tiers
    finally:
        _cleanup_tag(store, tag, ids["candidate"])


def test_done_with_pending_rows_clears_projection_on_reapprove(store: Any) -> None:
    """Counterexample 13: a re-approve of a done candidate clears its pending projection rows."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ids = _seed_pending_candidate(store, tag)
    try:
        approved = _approve(adapter, ids["candidate"], namespace=_NAMESPACE)
        assert approved["status"] == "approved", approved

        store.execute(
            "MATCH (a:TypedAssertion) WHERE a.subject_uuid = $s "
            "SET a.projection_pending = true",
            params={"s": ids["subject"]},
        )
        assert _pending_assertion_count(store, ids["subject"]) == 1

        again = _approve(adapter, ids["candidate"], namespace=_NAMESPACE)
        assert again["status"] == "already_approved", again
        # A broken recovery projection must fail this test, not be tolerated.
        assert _pending_assertion_count(store, ids["subject"]) == 0
        assert _assertion_count(store, tag) == 1
    finally:
        _cleanup_tag(store, tag, ids["candidate"])


def test_approve_without_a_fence_node_is_approved(store: Any) -> None:
    """Counterexample 12: a namespace with no EvidenceNamespaceFence node approves at epoch 0."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    namespace = f"{tag}-ns"
    ids = _seed_pending_candidate(store, tag, namespace=namespace)
    try:
        assert _count(
            store,
            "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) RETURN count(f) AS c",
            ns=namespace,
        ) == 0

        result = _approve(adapter, ids["candidate"], namespace=namespace)

        assert result["status"] == "approved", result
        assert result["assertion_ids"], result
        assert _assertion_count(store, tag) == 1
        state = _candidate_state(store, ids["candidate"])
        assert state["approval_state"] == "done"
        assert state["approval_erasure_epoch"] == 0
    finally:
        _cleanup_tag(store, tag, ids["candidate"])


def _approve_no_namespace(adapter: MemoryGraphAdapter, candidate_uuid: str) -> dict[str, Any]:
    service = CandidateService(graph_adapter=adapter, lifecycle_service=_UnusedLifecycle())
    return asyncio.run(service.approve(candidate_uuid, namespace=None, evidence_tier="agent"))


def test_approve_without_caller_namespace_uses_the_candidates_namespace(store: Any) -> None:
    """Fails if a no-namespace approve claims, writes or fences in 'default' not the candidate's ns."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    other = f"{tag}-ns-b"
    ids = _seed_pending_candidate(store, tag, namespace=other)
    try:
        _set_fence_epoch(store, "default", 3)
        _set_fence_epoch(store, other, 11)

        result = _approve_no_namespace(adapter, ids["candidate"])

        assert result["status"] == "approved", result
        assert result["assertion_ids"], result
        rows = store.execute(
            "MATCH (a:TypedAssertion) WHERE a.subject_uuid = $s RETURN a.namespace AS ns",
            params={"s": ids["subject"]},
        )
        assert rows and {row["ns"] for row in rows} == {other}
        evidence = store.execute(
            "MATCH (t:TurnEvidence {session_id: $sess}) RETURN t.namespace AS ns",
            params={"sess": "candidate:" + ids["candidate"]},
        )
        assert evidence and {row["ns"] for row in evidence} == {other}
        state = _candidate_state(store, ids["candidate"])
        assert state["approval_state"] == "done"
        assert state["approval_erasure_epoch"] == read_copy_epoch(store, other) == 11
    finally:
        _cleanup_tag(store, tag, ids["candidate"])
        store.execute(
            "MATCH (f:EvidenceNamespaceFence) WHERE f.namespace_key = $ns DETACH DELETE f",
            params={"ns": other},
        )
        store.execute(
            "MATCH (f:EvidenceNamespaceFence) WHERE f.namespace_key = 'default' "
            "AND f.erasure_epoch = 3 DETACH DELETE f"
        )


def test_approve_without_caller_namespace_cannot_bind_a_foreign_subject(store: Any) -> None:
    """Fails if the subject is looked up outside the candidate's namespace."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ns_a, ns_b = f"{tag}-ns-a", f"{tag}-ns-b"
    ids = _seed_pending_candidate(store, tag, namespace=ns_b)
    foreign = str(uuidlib.uuid4())
    _seed_subject(store, tag, foreign, ns_a)
    store.execute(
        "MATCH (c:Entity {uuid: $c}) SET c.candidate_structured = $s",
        params={"c": ids["candidate"], "s": _structured_json(foreign)},
    )
    try:
        result = _approve_no_namespace(adapter, ids["candidate"])

        assert result["status"] == "failed", result
        assert result["reason"] == "subject_unavailable", result
        assert _assertion_count(store, tag) == 0
        assert _subject_assertion_count(store, foreign) == 0
        assert _candidate_state(store, ids["candidate"])["scope"] == "CANDIDATE"
    finally:
        _cleanup_tag(store, tag, ids["candidate"])


# ------------------------------------------------- #1925: value-history and #1973: assertion vectors

#: The vector index dimension the live vector tests build (tests/test_vector_indexes_574_live.py).
_DIM = 8
_EMBED_VERSION = "candidate-approval-test-v1"
_EARLIER_AT = "2023-04-01T00:00:00+00:00"
_LATER_AT = "2023-07-01T00:00:00+00:00"
_SEATS_20 = "Apollo Service seats 20"
_SEATS_37 = "Apollo Service seats 37"


def _fixed_vector(text: str) -> list[float]:
    """The deterministic vector of one exact text: a fixed, unit-length ``_DIM``-float vector."""

    digest = hashlib.sha256(text.encode("utf-8")).digest()
    raw = [digest[index] / 255.0 for index in range(_DIM)]
    norm = sum(value * value for value in raw) ** 0.5 or 1.0
    return [round(value / norm, 6) for value in raw]


class _FakeGraphiti:
    """A deterministic embedder: each exact text maps to its one fixed vector."""

    def __init__(self, *, down: bool = False) -> None:
        self.down = down
        self.embedded: list[str] = []

    async def search_scored(
        self, query: str, *, num_results: int = 50, group_ids: list[str] | None = None,
    ) -> list[tuple[str, str, float]]:
        # Entity search: the approved value arrives through the scalar lane, not here.
        return []

    async def embed_query(self, text: str) -> list[float]:
        if self.down:
            raise RuntimeError("embedder unavailable")
        self.embedded.append(text)
        return _fixed_vector(text)


class _VectorLifecycle:
    """A ``LifecycleService`` stand-in that carries the fake Graphiti client only."""

    def __init__(self, client: Any) -> None:
        self.graphiti_client = client

    async def _check_contradictions_batch(self, entries: list[dict[str, Any]], **_kw: Any) -> int:
        raise AssertionError("the structured approve path must not run the contradiction check")


def _history_adapter(store: Any, *, history: bool) -> MemoryGraphAdapter:
    """An adapter whose history flag is set explicitly (``scalar_history_enabled``)."""

    return MemoryGraphAdapter(neo4j=store, scalar_history_enabled=history)


def _vector_service(adapter: MemoryGraphAdapter, client: Any) -> CandidateService:
    """A ``CandidateService`` whose assertion-vector fill embeds through ``client``."""

    return CandidateService(
        graph_adapter=adapter,
        lifecycle_service=_VectorLifecycle(client),
        assertion_embed_version=_EMBED_VERSION,
    )


def _approve_with_embedder(
    adapter: MemoryGraphAdapter, candidate_uuid: str, *, client: Any
) -> dict[str, Any]:
    service = _vector_service(adapter, client)
    return asyncio.run(
        service.approve(candidate_uuid, namespace=_NAMESPACE, evidence_tier=_TIER)
    )


def _seat_rows_json(subject_uuid: str, *, value: int, at: str, quote: str) -> str:
    """The structured JSON of one absolute count row for the seats slot."""

    return json.dumps(
        {
            "entity_uuid": subject_uuid,
            "rows": [
                {
                    "attribute": _ATTRIBUTE, "value_kind": "count", "unit": "",
                    "operation": "absolute", "scope": "", "value": value, "at": at,
                    "quote": quote,
                }
            ],
        }
    )


def _seed_value_candidate(
    store: Any, tag: str, *, value: int, at: str, quote: str
) -> dict[str, str]:
    """A fresh subject and a pending structured candidate that approves ``value`` for it."""

    ids = {"subject": str(uuidlib.uuid4()), "candidate": f"{tag}-candidate-{value}"}
    _seed_subject(store, tag, ids["subject"], _NAMESPACE)
    _seed_candidate(
        store, tag, candidate_uuid=ids["candidate"], namespace=_NAMESPACE, approval_token="",
        approval_state="pending", approval_tier=_TIER,
        structured_json=_seat_rows_json(ids["subject"], value=value, at=at, quote=quote),
    )
    return ids


def _write_claim_value(
    adapter: MemoryGraphAdapter, tag: str, subject_uuid: str, *, value: int, at: str
) -> str:
    """Write one value through the normal claim path (turn evidence + assertion) and fold it.

    The rebuild is the one the scalar perception path runs, so both Views exist before the test
    acts. Returns the assertion id.
    """

    text = f"Apollo Service seats {value}"
    turn = str(
        adapter.record_turn_evidence(
            text=text, role="user", namespace=_NAMESPACE, metadata={"test_tag": tag}
        )["turn_id"]
    )
    recorded = adapter.record_typed_assertion(
        TypedAssertion(
            subject_uuid=subject_uuid, subject_display="Apollo Service", attribute=_ATTRIBUTE,
            scope="", value_kind="count", unit="", operation="absolute", value=value,
            stated_span=text, span_start=0, span_end=len(text), episode_uuid=turn,
            valid_at=at, learned_at=at, evidence_tier=_TIER, perceiver_version="v1",
            namespace=_NAMESPACE, metadata={"test_tag": tag},
        ),
        read_epoch=int(adapter.read_gate_fence(_NAMESPACE).epoch),
    )
    assert recorded["binding_pending"] is False, recorded
    rebuilt = adapter.scalar_state_service().rebuild_scalar_projections(
        subject_uuid, namespace=_NAMESPACE, history_enabled=True
    )
    assert rebuilt["complete"] is True, rebuilt
    return str(recorded["assertion_id"])


def _as_number(raw: Any) -> float:
    return float(str(raw))


def _current_seats_value(adapter: MemoryGraphAdapter, subject_uuid: str) -> float:
    """The value the subject's current scalar_state View holds for the seats slot."""

    view = adapter.fetch_current_scalar_view_for_slot(
        subject_uuid=subject_uuid, attribute=_ATTRIBUTE, scope="", value_kind="count", unit="",
        namespace=_NAMESPACE,
    )
    assert view is not None, "the seats slot has no current scalar_state View"
    return _as_number(view.get("value"))


def _history_seats_values(adapter: MemoryGraphAdapter, subject_uuid: str) -> list[float]:
    """Every value the subject's current scalar_history Views list, in entry order."""

    values: list[float] = []
    for view in adapter.list_scalar_history_views(
        subject_uuid=subject_uuid, namespace=_NAMESPACE
    ):
        page = adapter.list_scalar_history_entries(view_uuid=str(view["uuid"]), limit=50)
        values.extend(_as_number(entry.get("value")) for entry in page.get("entries") or [])
    return values


def _history_view_count(store: Any, subject_uuid: str) -> int:
    return _count(
        store,
        "MATCH (v:Entity {view_kind:'scalar_history', view_subject_uuid:$s}) "
        "WHERE coalesce(v.view_current, true) RETURN count(v) AS c",
        s=subject_uuid,
    )


def _null_embedding_count(store: Any, subject_uuid: str) -> int:
    return _count(
        store,
        "MATCH (a:TypedAssertion) WHERE a.subject_uuid = $s AND a.name_embedding IS NULL "
        "RETURN count(a) AS c",
        s=subject_uuid,
    )


def _assertion_embed_versions(store: Any, subject_uuid: str) -> list[str]:
    rows = store.execute(
        "MATCH (a:TypedAssertion) WHERE a.subject_uuid = $s RETURN a.embed_version AS version",
        params={"s": subject_uuid},
    )
    return [str(row["version"]) for row in rows]


def _assertion_id_count(store: Any, assertion_id: str) -> int:
    return _count(
        store,
        "MATCH (a:TypedAssertion {assertion_id: $i}) RETURN count(a) AS c",
        i=assertion_id,
    )


def _assertion_episode_uuid(store: Any, assertion_id: str) -> str:
    """The provenance id (a turn_id for an approval row) the assertion names as its source."""

    rows = store.execute(
        "MATCH (a:TypedAssertion {assertion_id: $i}) RETURN a.episode_uuid AS episode",
        params={"i": assertion_id},
    )
    assert rows, assertion_id
    return str(rows[0]["episode"])


def _mark_erased(store: Any, tag: str, key: str, subject_uuid: str) -> None:
    """Write the permanent ``:ErasureMarker`` an erase leaves for one erasure key."""

    store.execute(
        "CREATE (:ErasureMarker {subject_uuid:$s, namespace_key:$ns, op_id:$op, test_tag:$t})",
        params={
            "s": subject_uuid, "ns": _NAMESPACE, "op": f"{tag}-op-{key}", "t": tag,
        },
    )


def _cleanup_new(store: Any, tag: str, candidates: list[str], subjects: list[str]) -> None:
    """Delete what the added tests wrote: tagged nodes, turn evidence, assertions and Views."""

    _cleanup(store, tag)
    for candidate in candidates:
        store.execute(
            "MATCH (n) WHERE n.metadata CONTAINS $t OR n.session_id = $sess "
            "DETACH DELETE n",
            params={"t": tag, "sess": "candidate:" + candidate},
        )
    for subject in subjects:
        store.execute(
            "MATCH (n) WHERE n.subject_uuid = $s DETACH DELETE n", params={"s": subject}
        )
        store.execute(
            "MATCH (v:Entity) WHERE v.view_subject_uuid = $s DETACH DELETE v",
            params={"s": subject},
        )


def test_approval_rebuilds_the_value_history_view_with_the_prior_value(store: Any) -> None:
    """Fails if approve rebuilds only the current-value View: the history keeps 20 and gains 37."""

    adapter = _history_adapter(store, history=True)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ids = _seed_value_candidate(store, tag, value=37, at=_LATER_AT, quote=_SEATS_37)
    try:
        _write_claim_value(adapter, tag, ids["subject"], value=20, at=_EARLIER_AT)
        assert _current_seats_value(adapter, ids["subject"]) == 20
        assert _history_seats_values(adapter, ids["subject"]) == [20]

        result = _approve_with_embedder(adapter, ids["candidate"], client=_FakeGraphiti())

        assert result["status"] == "approved", result
        assert _current_seats_value(adapter, ids["subject"]) == 37
        assert _history_seats_values(adapter, ids["subject"]) == [20, 37]
    finally:
        _cleanup_new(store, tag, [ids["candidate"]], [ids["subject"]])


def test_first_value_written_by_an_approval_gets_a_history_view(store: Any) -> None:
    """Fails if a subject with no prior value gets no scalar_history View from an approval."""

    adapter = _history_adapter(store, history=True)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ids = _seed_value_candidate(store, tag, value=37, at=_LATER_AT, quote=_SEATS_37)
    try:
        assert _history_view_count(store, ids["subject"]) == 0

        result = _approve_with_embedder(adapter, ids["candidate"], client=_FakeGraphiti())

        assert result["status"] == "approved", result
        assert _history_view_count(store, ids["subject"]) == 1
        assert _history_seats_values(adapter, ids["subject"]) == [37]
    finally:
        _cleanup_new(store, tag, [ids["candidate"]], [ids["subject"]])


def test_history_off_writes_no_history_view_and_marks_rows_complete(store: Any) -> None:
    """Fails if an approval with history off leaves a history View or a pending row behind."""

    adapter = _history_adapter(store, history=False)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ids = _seed_value_candidate(store, tag, value=37, at=_LATER_AT, quote=_SEATS_37)
    try:
        result = _approve_with_embedder(adapter, ids["candidate"], client=_FakeGraphiti())

        assert result["status"] == "approved", result
        assert _current_seats_value(adapter, ids["subject"]) == 37
        assert _history_view_count(store, ids["subject"]) == 0
        assert _pending_assertion_count(store, ids["subject"]) == 0
    finally:
        _cleanup_new(store, tag, [ids["candidate"]], [ids["subject"]])


def test_a_failed_history_rebuild_keeps_rows_pending_until_the_next_approve(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if rows are marked complete after an incomplete rebuild, or never completed at all."""

    adapter = _history_adapter(store, history=True)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ids = _seed_value_candidate(store, tag, value=37, at=_LATER_AT, quote=_SEATS_37)
    real = ScalarStateService.rebuild_scalar_history
    calls: list[str] = []

    def flaky(self: Any, subject_uuid: str, **kwargs: Any) -> dict[str, Any]:
        calls.append(subject_uuid)
        if len(calls) == 1:
            raise RuntimeError("history rebuild failed")
        return real(self, subject_uuid, **kwargs)

    monkeypatch.setattr(ScalarStateService, "rebuild_scalar_history", flaky)
    try:
        first = _approve_with_embedder(adapter, ids["candidate"], client=_FakeGraphiti())

        assert first["status"] == "approved", first
        assert calls, "the approval must reach the history rebuild"
        assert _pending_assertion_count(store, ids["subject"]) == 1
        assert _history_view_count(store, ids["subject"]) == 0

        again = _approve_with_embedder(adapter, ids["candidate"], client=_FakeGraphiti())

        assert again["status"] == "already_approved", again
        assert _pending_assertion_count(store, ids["subject"]) == 0
        assert _history_view_count(store, ids["subject"]) == 1
        assert _history_seats_values(adapter, ids["subject"]) == [37]
    finally:
        _cleanup_new(store, tag, [ids["candidate"]], [ids["subject"]])


def _recall_service(adapter: MemoryGraphAdapter, client: Any) -> RecallService:
    """A RecallService whose query embed and entity search are the fake client.

    scalar_view_authority_enabled is the current-value lane: it searches the assertion
    vectors and injects the current scalar_state View for each surfaced slot.
    """
    return RecallService(
        graphiti_client=client,
        graph_adapter=adapter,
        scoring_service=ScoringService(),
        scalar_view_authority_enabled=True,
    )


def test_approved_value_is_found_by_its_vector_with_no_manual_backfill(store: Any) -> None:
    """Drives approve -> RecallService.recall end to end, with no manual vector backfill.

    The embedder is a fake: embed_query returns _fixed_vector(_SEATS_37) for the query
    _SEATS_37 and search_scored returns no entity hits, so the value can only come back
    through the scalar observation and current-value lane (scalar_view_authority_enabled).
    Fails if the approval leaves its row unembedded, if the row is missing from the ranked
    results, or if the current-value verdict does not carry the approved 37.
    """

    adapter = _history_adapter(store, history=True)
    client = _FakeGraphiti()
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ids = _seed_value_candidate(store, tag, value=37, at=_LATER_AT, quote=_SEATS_37)
    try:
        result = _approve_with_embedder(adapter, ids["candidate"], client=client)

        assert result["status"] == "approved", result
        assert _SEATS_37 in client.embedded
        hits = adapter.search_assertion_embeddings(
            _fixed_vector(_SEATS_37), limit=10, namespaces=[_NAMESPACE]
        )
        found = [hit for hit in hits if hit["assertion_id"] in result["assertion_ids"]]
        assert found, hits
        assert found[0]["stated_span"] == _SEATS_37

        approved_id = str(found[0]["assertion_id"])
        recalled = asyncio.run(
            _recall_service(adapter, client).recall(_SEATS_37, namespace=_NAMESPACE)
        )

        assert approved_id in [m.uuid for m in recalled.results], recalled.results
        assert _SEATS_37 in [str(m.content) for m in recalled.results], recalled.results
        verdicts = [
            v for v in (recalled.authority_layer or ())
            if v.attribute == _ATTRIBUTE
        ]
        assert verdicts, recalled.authority_layer
        assert verdicts[0].kind == "current"
        assert float(verdicts[0].value) == 37.0
        assert _as_number(found[0]["value"]) == 37
        assert float(found[0]["cosine"]) > 0.99
    finally:
        _cleanup_new(store, tag, [ids["candidate"]], [ids["subject"]])


def test_embedder_down_at_approval_leaves_the_vector_to_the_scheduler(store: Any) -> None:
    """Fails if a failed embed blocks the approval, or the scheduler never fills the vector."""

    adapter = _history_adapter(store, history=True)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ids = _seed_value_candidate(store, tag, value=37, at=_LATER_AT, quote=_SEATS_37)
    try:
        result = _approve_with_embedder(
            adapter, ids["candidate"], client=_FakeGraphiti(down=True)
        )

        assert result["status"] == "approved", result
        assert _null_embedding_count(store, ids["subject"]) == 1

        outcome = asyncio.run(
            advance_candidate_approvals(_vector_service(adapter, _FakeGraphiti()), adapter)
        )

        assert outcome["embedded"] >= 1, outcome
        assert _null_embedding_count(store, ids["subject"]) == 0
        assert _assertion_embed_versions(store, ids["subject"]) == [_EMBED_VERSION]
    finally:
        _cleanup_new(store, tag, [ids["candidate"]], [ids["subject"]])


def test_erase_between_the_vector_read_and_write_stores_nothing(store: Any) -> None:
    """Fails if the vector write recreates an assertion erased after the read that returned it."""

    adapter = _history_adapter(store, history=True)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ids = _seed_value_candidate(store, tag, value=37, at=_LATER_AT, quote=_SEATS_37)
    try:
        result = _approve_with_embedder(
            adapter, ids["candidate"], client=_FakeGraphiti(down=True)
        )
        assert result["status"] == "approved", result
        rows = adapter.unembedded_candidate_assertions(uuid=ids["candidate"], limit=20)
        assert [row["assertion_id"] for row in rows] == result["assertion_ids"]
        assertion_id = str(rows[0]["assertion_id"])

        store.execute(
            "MATCH (a:TypedAssertion {assertion_id: $i}) DETACH DELETE a",
            params={"i": assertion_id},
        )
        stored = adapter.store_candidate_assertion_vectors(
            rows=[
                {
                    "assertion_id": assertion_id,
                    "stated_span": rows[0]["stated_span"],
                    "vector": _fixed_vector(str(rows[0]["stated_span"])),
                }
            ],
            embed_version=_EMBED_VERSION,
        )

        assert stored == 0
        assert _assertion_id_count(store, assertion_id) == 0
        assert _assertion_count(store, tag) == 0
    finally:
        _cleanup_new(store, tag, [ids["candidate"]], [ids["subject"]])


def test_an_erase_after_the_vector_read_keeps_the_quote_from_the_embedder(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if the fill sends a quote whose subject was marked erased after the read."""

    adapter = _history_adapter(store, history=True)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    ids = _seed_value_candidate(store, tag, value=37, at=_LATER_AT, quote=_SEATS_37)
    try:
        result = _approve_with_embedder(
            adapter, ids["candidate"], client=_FakeGraphiti(down=True)
        )
        assert result["status"] == "approved", result
        read = adapter.unembedded_candidate_assertions
        found: list[str] = []

        def _read_then_erase(**kwargs: Any) -> list[dict[str, Any]]:
            rows = read(**kwargs)
            found.extend(str(row["assertion_id"]) for row in rows)
            _mark_erased(store, tag, "subject", ids["subject"])
            return rows

        monkeypatch.setattr(adapter, "unembedded_candidate_assertions", _read_then_erase)
        client = _FakeGraphiti()

        stored = asyncio.run(
            _vector_service(adapter, client).fill_missing_vectors(uuid=ids["candidate"])
        )

        assert found == result["assertion_ids"]
        assert stored == 0
        assert client.embedded == []
    finally:
        _cleanup_new(store, tag, [ids["candidate"]], [ids["subject"]])


def test_unembedded_read_skips_erased_sources_superseded_and_marked_rows(store: Any) -> None:
    """Fails if the vector read returns a superseded row or one its subject, source or id marks."""

    adapter = _history_adapter(store, history=True)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    subject, other = str(uuidlib.uuid4()), str(uuidlib.uuid4())
    _seed_subject(store, tag, subject, _NAMESPACE)
    _seed_subject(store, tag, other, _NAMESPACE)
    owners = {
        "control": subject, "superseded": subject, "assertion": subject,
        "source": subject, "subject": other,
    }
    candidates = {name: f"{tag}-candidate-{name}" for name in owners}
    for index, (name, owner) in enumerate(owners.items()):
        value = 10 + index
        _seed_candidate(
            store, tag, candidate_uuid=candidates[name], namespace=_NAMESPACE, approval_token="",
            approval_state="pending", approval_tier=_TIER,
            structured_json=_seat_rows_json(
                owner, value=value, at=_LATER_AT, quote=f"Apollo Service seats {value}"
            ),
        )
    try:
        rows: dict[str, str] = {}
        for name, candidate in candidates.items():
            result = _approve_with_embedder(
                adapter, candidate, client=_FakeGraphiti(down=True)
            )
            assert result["status"] == "approved", result
            rows[name] = str(result["assertion_ids"][0])

        store.execute(
            "MATCH (a:TypedAssertion {assertion_id: $i}) SET a.superseded = true",
            params={"i": rows["superseded"]},
        )
        for key, target in (
            ("assertion", rows["assertion"]),
            ("source", _assertion_episode_uuid(store, rows["source"])),
            ("subject", other),
        ):
            _mark_erased(store, tag, key, target)

        readable = adapter.unembedded_candidate_assertions(
            uuid=candidates["control"], limit=20
        )
        assert [row["assertion_id"] for row in readable] == [rows["control"]]
        for name in ("superseded", "assertion", "source", "subject"):
            assert adapter.unembedded_candidate_assertions(
                uuid=candidates[name], limit=20
            ) == [], name
    finally:
        _cleanup_new(store, tag, list(candidates.values()), [subject, other])


def test_ordinary_assertion_without_a_vector_is_neither_returned_nor_filled(store: Any) -> None:
    """Fails if the vector fill picks up assertions no candidate approval founded."""

    adapter = _history_adapter(store, history=True)
    tag = f"test-candidate-service-{uuidlib.uuid4()}"
    subject = str(uuidlib.uuid4())
    _seed_subject(store, tag, subject, _NAMESPACE)
    try:
        assertion_id = _write_claim_value(adapter, tag, subject, value=20, at=_EARLIER_AT)

        rows = adapter.unembedded_candidate_assertions(uuid=None, limit=100)
        assert assertion_id not in [str(row["assertion_id"]) for row in rows]
        written = asyncio.run(
            _vector_service(adapter, _FakeGraphiti()).fill_missing_vectors(limit=20)
        )

        assert written == 0
        assert _null_embedding_count(store, subject) == 1
    finally:
        _cleanup_new(store, tag, [], [subject])
