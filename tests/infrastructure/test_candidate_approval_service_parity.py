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
import json
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import read_copy_epoch
from menhir.services.candidate_service import CandidateService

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
