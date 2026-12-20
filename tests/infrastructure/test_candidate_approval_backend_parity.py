"""The candidate-approval saga on BOTH graph engines, through the production entry points.

Approving a structured candidate is a saga: ``claim_candidate_approval`` moves a ``pending``/
``failed`` candidate to ``binding`` with a fresh token, subject and erasure epoch;
``write_approved_candidate`` then flips it to ``PERSISTENT``/``done`` under the copy fence; and
``fail_candidate_approval`` returns an unfinished claim to ``failed`` with an error code so the
next attempt can claim it again. These tests build the same graph on Neo4j and FalkorDBLite and
assert what each engine does: a claim race has exactly one winner, a write race writes exactly
once, a stale token, subject or epoch writes nothing, an epoch that moved after the claim fences
the write and can be re-claimed, a deleted subject writes nothing, reject refuses a binding claim
and accepts a failed one, and a namespace with no fence node claims at epoch 0.

This mirrors ``tests/infrastructure/test_candidate_write_backend_parity.py``: the same fixtures
and helpers, copied rather than imported. It is a live test (``@pytest.mark.online``): run it
against the stood-up test instances, not in CI's offline selection. All names are invented.
"""

from __future__ import annotations

import json
import threading
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.candidate_write import CandidateWrite, build_candidate_write
from menhir.domain.structured_candidate import parse_structured_candidate
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import read_copy_epoch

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

    repo = FalkorLiteRepository(tmp_path / "candidate-approval.rdb")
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
    structured_json: str | None = None,
) -> None:
    store.execute(
        """
        CREATE (c:Entity {uuid:$c, name:'Apollo Service seats', test_tag:$t, namespace:$ns,
                          group_id:$ns, freshness:'ACTIVE', scope:'CANDIDATE',
                          candidate_structured:$structured,
                          approval_state:$state, approval_token:$token,
                          approval_subject_uuid:$subject, approval_erasure_epoch:$epoch})
        """,
        params={
            "c": candidate_uuid, "t": tag, "ns": namespace,
            "structured": structured_json,
            "state": approval_state, "token": approval_token,
            "subject": approval_subject_uuid, "epoch": approval_erasure_epoch,
        },
    )


def _structured() -> Any:
    """One structured row: the same slot, value, quote and world-time the record path writes."""

    return parse_structured_candidate(
        {
            "entity_uuid": "placeholder",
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


def _candidate_write(
    *, candidate_uuid: str, namespace: str, subject_uuid: str
) -> CandidateWrite:
    return build_candidate_write(
        candidate_uuid=candidate_uuid,
        namespace=namespace,
        structured=_structured(),
        subject_uuid=subject_uuid,
        subject_display="Apollo Service",
        tier=_TIER,
        fallback_valid_at=_T1,
        learned_at=_T2,
    )


def _write(
    adapter: MemoryGraphAdapter,
    *,
    candidate_uuid: str,
    approval_token: str,
    namespace: str,
    subject_uuid: str,
    write: CandidateWrite,
    read_epoch: int | None,
) -> dict[str, Any]:
    return adapter.write_approved_candidate(
        candidate_uuid=candidate_uuid,
        approval_token=approval_token,
        namespace=namespace,
        subject_uuid=subject_uuid,
        write=write,
        read_epoch=read_epoch,
    )


def _claim(
    adapter: MemoryGraphAdapter,
    *,
    candidate_uuid: str,
    namespace: str,
    subject_uuid: str,
    token: str,
) -> dict[str, Any] | None:
    return adapter.claim_candidate_approval(
        uuid=candidate_uuid,
        namespace=namespace,
        subject_uuid=subject_uuid,
        token=token,
        tier=_TIER,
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


def _candidate_exists(store: Any, candidate_uuid: str) -> bool:
    return _count(
        store,
        "MATCH (c:Entity {uuid: $c}) RETURN count(c) AS c",
        c=candidate_uuid,
    ) == 1


def _assertion_count(store: Any, tag: str) -> int:
    return _count(
        store,
        "MATCH (a:TypedAssertion) WHERE a.subject_uuid STARTS WITH $t RETURN count(a) AS c",
        t=tag,
    )


def _turn_evidence_count(store: Any, tag: str) -> int:
    return _count(
        store,
        "MATCH (te:TurnEvidence) WHERE te.session_id STARTS WITH ('candidate:' + $t) "
        "RETURN count(te) AS c",
        t=tag,
    )


def _set_fence_epoch(store: Any, namespace: str, epoch: int) -> None:
    store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "SET f.erasure_epoch = $epoch, f.generation = coalesce(f.generation, 0), "
        "f.erasing_ops = coalesce(f.erasing_ops, [])",
        params={"ns": namespace, "epoch": epoch},
    )


@pytest.fixture
def candidate_graph(store: Any) -> Iterator[dict[str, str]]:
    """A subject, a pending structured candidate, and the namespace fence."""

    tag = f"test-candidate-approval-{uuidlib.uuid4()}"
    ids = {
        "tag": tag,
        "subject": f"{tag}-subject",
        "candidate": f"{tag}-candidate",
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
        structured_json=_structured_json(ids["subject"]),
    )
    store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "ON CREATE SET f.generation = 0, f.erasure_epoch = 0, f.erasing_ops = []",
        params={"ns": _NAMESPACE},
    )
    initial_epoch = read_copy_epoch(store, _NAMESPACE)
    yield ids
    # Tests 5 and 6 move the shared 'default' fence epoch; put it back.
    _set_fence_epoch(store, _NAMESPACE, initial_epoch or 0)
    _cleanup(store, tag)
    store.execute(
        "MATCH (n) WHERE n.subject_uuid STARTS WITH $t OR n.session_id = $sess "
        "DETACH DELETE n",
        params={"t": tag, "sess": "candidate:" + ids["candidate"]},
    )


@pytest.mark.online
def test_claim_race_has_exactly_one_winner(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if two concurrent claims both win, or the stored token is not the winner's."""

    if _is_falkor(store):
        pytest.skip("FalkorDBLite writes are serialized per process; no claim race to run")

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = candidate_graph["tag"]
    tokens = [f"{tag}-token-a", f"{tag}-token-b"]
    barrier = threading.Barrier(2)
    results: list[dict[str, Any] | None] = [None, None]

    def claim(index: int) -> None:
        barrier.wait()
        results[index] = _claim(
            adapter,
            candidate_uuid=candidate_graph["candidate"],
            namespace=_NAMESPACE,
            subject_uuid=candidate_graph["subject"],
            token=tokens[index],
        )

    threads = [threading.Thread(target=claim, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    winners = [index for index, row in enumerate(results) if row is not None]
    assert len(winners) == 1, results
    winner = winners[0]
    assert results[winner]["approval_token"] == tokens[winner]
    assert results[winner]["approval_state"] == "binding"

    state = _candidate_state(store, candidate_graph["candidate"])
    assert state["approval_state"] == "binding"
    assert state["approval_token"] == tokens[winner]
    assert state["approval_attempts"] == 1


@pytest.mark.online
def test_write_race_writes_exactly_once(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if two concurrent writes with the same token both write, or neither does."""

    if _is_falkor(store):
        pytest.skip("FalkorDBLite writes are serialized per process; no write race to run")

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = candidate_graph["tag"]
    claimed = _claim(
        adapter,
        candidate_uuid=candidate_graph["candidate"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
        token=candidate_graph["token"],
    )
    assert claimed is not None, "the claim must bind before the write race"
    write = _candidate_write(
        candidate_uuid=candidate_graph["candidate"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
    )
    epoch = read_copy_epoch(store, _NAMESPACE)
    barrier = threading.Barrier(2)
    results: list[dict[str, Any]] = [{}, {}]

    def approve(index: int) -> None:
        barrier.wait()
        results[index] = _write(
            adapter,
            candidate_uuid=candidate_graph["candidate"],
            approval_token=candidate_graph["token"],
            namespace=_NAMESPACE,
            subject_uuid=candidate_graph["subject"],
            write=write,
            read_epoch=epoch,
        )

    threads = [threading.Thread(target=approve, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    statuses = sorted(result.get("status") for result in results)
    assert statuses == ["not_written", "written"], results
    assert _assertion_count(store, tag) == 1
    assert _turn_evidence_count(store, tag) == 1
    state = _candidate_state(store, candidate_graph["candidate"])
    assert state["scope"] == "CANDIDATE"
    assert state["approval_state"] == "done"


@pytest.mark.online
def test_stale_token_writes_nothing(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if a token from a failed claim still writes, or the live token does not."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = candidate_graph["tag"]
    candidate = candidate_graph["candidate"]
    subject = candidate_graph["subject"]
    first = f"{tag}-token-1"
    second = f"{tag}-token-2"

    assert _claim(
        adapter,
        candidate_uuid=candidate,
        namespace=_NAMESPACE,
        subject_uuid=subject,
        token=first,
    ) is not None
    assert adapter.fail_candidate_approval(
        uuid=candidate, namespace=_NAMESPACE, token=first, code="boom"
    ) is True
    assert _candidate_state(store, candidate)["approval_state"] == "failed"

    reclaimed = _claim(
        adapter,
        candidate_uuid=candidate,
        namespace=_NAMESPACE,
        subject_uuid=subject,
        token=second,
    )
    assert reclaimed is not None
    assert reclaimed["approval_token"] == second
    assert reclaimed["approval_attempts"] == 2

    write = _candidate_write(
        candidate_uuid=candidate, namespace=_NAMESPACE, subject_uuid=subject
    )
    epoch = read_copy_epoch(store, _NAMESPACE)
    stale = _write(
        adapter,
        candidate_uuid=candidate,
        approval_token=first,
        namespace=_NAMESPACE,
        subject_uuid=subject,
        write=write,
        read_epoch=epoch,
    )
    assert stale == {"status": "not_written"}
    assert _assertion_count(store, tag) == 0
    assert _turn_evidence_count(store, tag) == 0
    assert _candidate_state(store, candidate)["approval_state"] == "binding"

    live = _write(
        adapter,
        candidate_uuid=candidate,
        approval_token=second,
        namespace=_NAMESPACE,
        subject_uuid=subject,
        write=write,
        read_epoch=epoch,
    )
    assert live["status"] == "written", live
    assert _assertion_count(store, tag) == 1
    assert _turn_evidence_count(store, tag) == 1


@pytest.mark.online
def test_stale_subject_writes_nothing(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if a write naming a different subject than the claim bound still writes."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = candidate_graph["tag"]
    candidate = candidate_graph["candidate"]
    other_subject = f"{tag}-other-subject"
    _seed_subject(store, tag, other_subject, _NAMESPACE)

    claimed = _claim(
        adapter,
        candidate_uuid=candidate,
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
        token=candidate_graph["token"],
    )
    assert claimed is not None
    assert claimed["approval_subject_uuid"] == candidate_graph["subject"]

    write = _candidate_write(
        candidate_uuid=candidate, namespace=_NAMESPACE, subject_uuid=other_subject
    )
    result = _write(
        adapter,
        candidate_uuid=candidate,
        approval_token=candidate_graph["token"],
        namespace=_NAMESPACE,
        subject_uuid=other_subject,
        write=write,
        read_epoch=read_copy_epoch(store, _NAMESPACE),
    )

    assert result == {"status": "not_written"}
    assert _assertion_count(store, tag) == 0
    assert _turn_evidence_count(store, tag) == 0
    assert _candidate_state(store, candidate)["approval_state"] == "binding"


@pytest.mark.online
def test_stale_epoch_writes_nothing(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if the statement's epoch guard admits a write whose epoch differs from the claim's."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = candidate_graph["tag"]
    candidate = candidate_graph["candidate"]
    subject = candidate_graph["subject"]

    claimed = _claim(
        adapter,
        candidate_uuid=candidate,
        namespace=_NAMESPACE,
        subject_uuid=subject,
        token=candidate_graph["token"],
    )
    assert claimed is not None
    base = claimed["approval_erasure_epoch"]
    stale_epoch = base + 7

    # The claim stored `base`; the fence now says `stale_epoch` and the caller read it. The copy
    # fence passes (read_epoch == fence), so only the statement's own epoch guard can refuse.
    _set_fence_epoch(store, _NAMESPACE, stale_epoch)
    assert read_copy_epoch(store, _NAMESPACE) == stale_epoch
    assert _candidate_state(store, candidate)["approval_erasure_epoch"] == base

    write = _candidate_write(
        candidate_uuid=candidate, namespace=_NAMESPACE, subject_uuid=subject
    )
    result = _write(
        adapter,
        candidate_uuid=candidate,
        approval_token=candidate_graph["token"],
        namespace=_NAMESPACE,
        subject_uuid=subject,
        write=write,
        read_epoch=stale_epoch,
    )

    assert result == {"status": "not_written"}
    assert _assertion_count(store, tag) == 0
    assert _turn_evidence_count(store, tag) == 0
    assert _candidate_state(store, candidate)["approval_state"] == "binding"


@pytest.mark.online
def test_epoch_moved_after_claim_fences_then_reclaims(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if an epoch bumped after the claim is not fenced, or the re-claim cannot write."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = candidate_graph["tag"]
    candidate = candidate_graph["candidate"]
    subject = candidate_graph["subject"]

    claimed = _claim(
        adapter,
        candidate_uuid=candidate,
        namespace=_NAMESPACE,
        subject_uuid=subject,
        token=candidate_graph["token"],
    )
    assert claimed is not None
    base = claimed["approval_erasure_epoch"]

    _set_fence_epoch(store, _NAMESPACE, base + 1)
    new_epoch = read_copy_epoch(store, _NAMESPACE)
    assert new_epoch == base + 1

    write = _candidate_write(
        candidate_uuid=candidate, namespace=_NAMESPACE, subject_uuid=subject
    )
    fenced = _write(
        adapter,
        candidate_uuid=candidate,
        approval_token=candidate_graph["token"],
        namespace=_NAMESPACE,
        subject_uuid=subject,
        write=write,
        read_epoch=base,
    )
    assert fenced == {"status": "fenced", "reason": "epoch_moved"}
    assert _assertion_count(store, tag) == 0
    assert _turn_evidence_count(store, tag) == 0

    assert adapter.fail_candidate_approval(
        uuid=candidate,
        namespace=_NAMESPACE,
        token=candidate_graph["token"],
        code="fenced:epoch_moved",
    ) is True
    failed = _candidate_state(store, candidate)
    assert failed["approval_state"] == "failed"
    assert failed["approval_error"] == "fenced:epoch_moved"

    retoken = f"{tag}-token-2"
    reclaimed = _claim(
        adapter,
        candidate_uuid=candidate,
        namespace=_NAMESPACE,
        subject_uuid=subject,
        token=retoken,
    )
    assert reclaimed is not None
    assert reclaimed["approval_erasure_epoch"] == new_epoch
    assert reclaimed["approval_attempts"] == 2

    written = _write(
        adapter,
        candidate_uuid=candidate,
        approval_token=retoken,
        namespace=_NAMESPACE,
        subject_uuid=subject,
        write=write,
        read_epoch=new_epoch,
    )
    assert written["status"] == "written", written
    assert _assertion_count(store, tag) == 1
    assert _turn_evidence_count(store, tag) == 1
    assert _candidate_state(store, candidate)["approval_state"] == "done"


@pytest.mark.online
def test_subject_deleted_between_claim_and_write(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if a subject deleted after the claim still receives rows, or the fail is refused."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = candidate_graph["tag"]
    candidate = candidate_graph["candidate"]
    subject = candidate_graph["subject"]

    claimed = _claim(
        adapter,
        candidate_uuid=candidate,
        namespace=_NAMESPACE,
        subject_uuid=subject,
        token=candidate_graph["token"],
    )
    assert claimed is not None

    store.execute(
        "MATCH (n:Entity {uuid: $s}) DETACH DELETE n",
        params={"s": subject},
    )
    write = _candidate_write(
        candidate_uuid=candidate, namespace=_NAMESPACE, subject_uuid=subject
    )
    result = _write(
        adapter,
        candidate_uuid=candidate,
        approval_token=candidate_graph["token"],
        namespace=_NAMESPACE,
        subject_uuid=subject,
        write=write,
        read_epoch=read_copy_epoch(store, _NAMESPACE),
    )

    assert result == {"status": "not_written"}
    assert _assertion_count(store, tag) == 0
    assert _turn_evidence_count(store, tag) == 0

    assert adapter.fail_candidate_approval(
        uuid=candidate,
        namespace=_NAMESPACE,
        token=candidate_graph["token"],
        code="subject_unavailable",
    ) is True
    state = _candidate_state(store, candidate)
    assert state["approval_state"] == "failed"
    assert state["approval_error"] == "subject_unavailable"


@pytest.mark.online
def test_reject_refuses_a_binding_claim(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if reject deletes a candidate whose approval claim is binding."""

    adapter = MemoryGraphAdapter(neo4j=store)
    candidate = candidate_graph["candidate"]

    claimed = _claim(
        adapter,
        candidate_uuid=candidate,
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
        token=candidate_graph["token"],
    )
    assert claimed is not None
    before = _candidate_state(store, candidate)
    assert before["approval_state"] == "binding"

    assert adapter.reject_candidate(candidate, namespace=_NAMESPACE) is False
    assert _candidate_exists(store, candidate) is True
    assert _candidate_state(store, candidate) == before


@pytest.mark.online
def test_reject_accepts_failed_and_refuses_done(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if reject refuses a failed candidate, or deletes an approved one."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = candidate_graph["tag"]
    candidate = candidate_graph["candidate"]
    subject = candidate_graph["subject"]

    assert _claim(
        adapter,
        candidate_uuid=candidate,
        namespace=_NAMESPACE,
        subject_uuid=subject,
        token=candidate_graph["token"],
    ) is not None
    assert adapter.fail_candidate_approval(
        uuid=candidate, namespace=_NAMESPACE, token=candidate_graph["token"], code="boom"
    ) is True
    assert adapter.reject_candidate(candidate, namespace=_NAMESPACE) is True
    assert _candidate_exists(store, candidate) is False

    done_candidate = f"{tag}-done-candidate"
    done_token = f"{tag}-done-token"
    _seed_candidate(
        store,
        tag,
        candidate_uuid=done_candidate,
        namespace=_NAMESPACE,
        approval_token=done_token,
        approval_state="binding",
        approval_subject_uuid=subject,
        approval_erasure_epoch=0,
        structured_json=_structured_json(subject),
    )
    write = _candidate_write(
        candidate_uuid=done_candidate, namespace=_NAMESPACE, subject_uuid=subject
    )
    written = _write(
        adapter,
        candidate_uuid=done_candidate,
        approval_token=done_token,
        namespace=_NAMESPACE,
        subject_uuid=subject,
        write=write,
        read_epoch=read_copy_epoch(store, _NAMESPACE),
    )
    assert written["status"] == "written", written
    assert _candidate_state(store, done_candidate)["approval_state"] == "done"

    assert adapter.reject_candidate(done_candidate, namespace=_NAMESPACE) is False
    assert _candidate_exists(store, done_candidate) is True


@pytest.mark.online
def test_claim_without_a_fence_node_stores_epoch_zero(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if a namespace with no fence node claims at a non-zero epoch or cannot write."""

    adapter = MemoryGraphAdapter(neo4j=store)
    tag = candidate_graph["tag"]
    namespace = f"{tag}-ns"
    subject = f"{tag}-ns-subject"
    candidate = f"{tag}-ns-candidate"
    token = f"{tag}-ns-token"

    _seed_subject(store, tag, subject, namespace)
    _seed_candidate(
        store,
        tag,
        candidate_uuid=candidate,
        namespace=namespace,
        approval_token="",
        approval_state="pending",
        approval_subject_uuid=None,
        approval_erasure_epoch=0,
        structured_json=_structured_json(subject),
    )
    assert _count(
        store,
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) RETURN count(f) AS c",
        ns=namespace,
    ) == 0

    claimed = _claim(
        adapter,
        candidate_uuid=candidate,
        namespace=namespace,
        subject_uuid=subject,
        token=token,
    )
    assert claimed is not None
    assert claimed["approval_erasure_epoch"] == 0

    write = _candidate_write(
        candidate_uuid=candidate, namespace=namespace, subject_uuid=subject
    )
    result = _write(
        adapter,
        candidate_uuid=candidate,
        approval_token=token,
        namespace=namespace,
        subject_uuid=subject,
        write=write,
        read_epoch=read_copy_epoch(store, namespace),
    )

    assert result["status"] == "written", result
    assert _assertion_count(store, tag) == 1
    assert _turn_evidence_count(store, tag) == 1
    assert _candidate_state(store, candidate)["approval_state"] == "done"


@pytest.mark.online
def test_read_candidate_approval_reports_done_and_parses_structured(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if the approval read hides a done candidate, drops the payload, or leaks a silo."""

    adapter = MemoryGraphAdapter(neo4j=store)
    candidate = candidate_graph["candidate"]
    subject = candidate_graph["subject"]

    claimed = _claim(
        adapter,
        candidate_uuid=candidate,
        namespace=_NAMESPACE,
        subject_uuid=subject,
        token=candidate_graph["token"],
    )
    assert claimed is not None
    write = _candidate_write(
        candidate_uuid=candidate, namespace=_NAMESPACE, subject_uuid=subject
    )
    written = _write(
        adapter,
        candidate_uuid=candidate,
        approval_token=candidate_graph["token"],
        namespace=_NAMESPACE,
        subject_uuid=subject,
        write=write,
        read_epoch=read_copy_epoch(store, _NAMESPACE),
    )
    assert written["status"] == "written", written

    # A done structured candidate stays scope='CANDIDATE' (hidden from lists and recall), so the
    # single-candidate read still finds it and reports it done.
    fetched = adapter.fetch_candidate(candidate, namespace=_NAMESPACE)
    assert fetched is not None
    assert fetched["approval_state"] == "done"

    row = adapter.read_candidate_approval(uuid=candidate, namespace=_NAMESPACE)
    assert row is not None
    assert row["scope"] == "CANDIDATE"
    assert row["approval_state"] == "done"
    assert row["approval_token"] == candidate_graph["token"]
    assert row["approval_subject_uuid"] == subject
    assert row["structured"] == json.loads(_structured_json(subject))

    assert adapter.read_candidate_approval(
        uuid=candidate, namespace=f"{candidate_graph['tag']}-other-tenant"
    ) is None
