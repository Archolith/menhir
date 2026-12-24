"""``write_approved_candidate`` on BOTH graph engines, through the production entry points.

Approving a structured candidate is ONE fenced Cypher statement
(:func:`menhir.infrastructure.candidate_write_repository.write_approved_candidate`): it matches the
candidate by ``approval_token``, matches the subject as an ordinary entity, creates the single
evidence ``:TurnEvidence``, writes every row's ``:TypedAssertionHead``/``:TypedAssertion``/edges,
and flips the candidate to ``CANDIDATE``/``done``. These tests build the same graph on Neo4j and
FalkorDBLite and assert what each engine produces: the written rows are equivalent to the rows
``record_turn_evidence`` + ``record_assertion`` write for the same slot, value, quote and times;
a wrong token, a non-``binding`` state, a deleted subject and a marked or epoch-moved namespace
write nothing; and a success writes N rows, flips the candidate, and refuses a second call.

Entry points driven here: ``MemoryGraphAdapter(neo4j=store)`` (``record_turn_evidence``,
``record_assertion``, ``write_approved_candidate``), ``build_candidate_write`` from
``menhir.domain.candidate_write``, and ``read_copy_epoch`` from
``menhir.infrastructure.publish_fence`` for the fence epoch the write is fenced against. All names
are invented.
"""

from __future__ import annotations

import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.candidate_write import CandidateWrite, build_candidate_write
from menhir.domain.structured_candidate import parse_structured_candidate
from menhir.domain.typed_assertion import TypedAssertion
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import read_copy_epoch

_T1 = "2023-01-01T00:00:00+00:00"
_T2 = "2023-05-20T00:00:00+00:00"
_QUOTE = "Apollo Service seats 6"
_ATTRIBUTE = "seats"
_VALUE = 6
_NAMESPACE = "default"

#: Property keys compared between the two write paths, per node label. Every key the two writers
#: set on that label, minus the ignored ones below.
_ASSERTION_KEYS = (
    "identity_version", "claim_key", "source_key", "subject_uuid", "subject_display",
    "attribute", "scope", "value_kind", "unit", "operation", "value", "value_json",
    "stated_span", "span_start", "span_end", "claim_ordinal", "episode_uuid", "valid_at",
    "learned_at", "time_basis", "evidence_tier", "evidence_rank", "perceiver_version",
    "perceiver_rank", "namespace", "absolute_semantics", "importance", "count_object",
    "count_item", "count_action", "activation_pending", "name_embedding", "embed_version",
    "superseded", "binding_pending", "projection_pending",
)
_HEAD_KEYS = ("namespace", "identity_version")
_MARKER_KEYS = ("rank",)

#: Keys deliberately NOT compared, with the reason each is ignored. Everything else the two write
#: paths set must be equal.
IGNORED_KEYS: dict[str, str] = {
    "assertion_id": "a randomUuid() minted per write; the two paths cannot share it",
    "recorded_at": "the write instant, which differs between the two writes",
    "created_at": "the write instant, which differs between the two writes",
    "write_at": "the write instant, which differs between the two writes",
    "metadata": "the candidate path stamps candidate_uuid/candidate_row; the record path does not",
    "namespace": "the candidate path stamps the caller namespace; the record path the assertion's",
    "episode_uuid": "the candidate path grounds rows in its deterministic turn id, the record path "
                    "in the episode uuid the caller passed",
    "source_key": "a hash embedding episode_uuid, so it differs with the grounding anchor",
    "claim_key": "a hash embedding subject_uuid and episode_uuid, so it differs with the anchor",
    "assertion_key": "a hash embedding source_key, so it differs with the grounding anchor",
    "span_start": "the candidate path offsets the quote inside the joined evidence text",
    "span_end": "the candidate path offsets the quote inside the joined evidence text",
    "turn_key": "the candidate path scopes its own deterministic turn key",
    "turn_id": "the candidate path mints a deterministic turn id per candidate",
    "session_id": "the candidate path stamps 'candidate:<uuid>'; the record path stores the caller's",
    "source_kind": "the candidate path stamps 'agent_quoted'; the record path stores the caller's",
    "prompt_length": "derived from the evidence text, which differs between the two paths",
    "prompt_hash": "derived from the evidence text, which differs between the two paths",
    "evidence_generation": "read from the namespace fence by the candidate path only",
    "_created": "a write-time marker, not durable state",
    "subject_uuid": "each path writes to its own seeded subject",
}


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "candidate-write.rdb")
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
) -> None:
    store.execute(
        """
        CREATE (c:Entity {uuid:$c, name:'Apollo Service seats', test_tag:$t, namespace:$ns,
                          group_id:$ns, freshness:'ACTIVE', scope:'CANDIDATE',
                          approval_state:$state, approval_token:$token,
                          approval_subject_uuid:$subject, approval_erasure_epoch:$epoch})
        """,
        params={
            "c": candidate_uuid, "t": tag, "ns": namespace,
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


def _candidate_write(
    *, candidate_uuid: str, namespace: str, subject_uuid: str
) -> CandidateWrite:
    return build_candidate_write(
        candidate_uuid=candidate_uuid,
        namespace=namespace,
        structured=_structured(),
        subject_uuid=subject_uuid,
        subject_display="Apollo Service",
        tier="user",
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


def _assertion_props(store: Any, *, subject_uuid: str) -> dict[str, Any]:
    """The one assertion bound to ``subject_uuid``, projected to the compared keys."""

    projection = ", ".join(f"a.{key} AS {key}" for key in _ASSERTION_KEYS)
    rows = store.execute(
        f"MATCH (a:TypedAssertion {{subject_uuid: $s}}) RETURN {projection}",
        params={"s": subject_uuid},
    )
    assert len(rows) == 1, rows
    return dict(rows[0])


def _head_props(store: Any, *, subject_uuid: str) -> dict[str, Any]:
    projection = ", ".join(f"h.{key} AS {key}" for key in _HEAD_KEYS)
    rows = store.execute(
        f"MATCH (h:TypedAssertionHead {{subject_uuid: $s}}) RETURN {projection}",
        params={"s": subject_uuid},
    )
    assert len(rows) == 1, rows
    return dict(rows[0])


def _marker_props(store: Any, *, turn_id: str) -> dict[str, Any]:
    projection = ", ".join(f"rm.{key} AS {key}" for key in _MARKER_KEYS)
    rows = store.execute(
        f"MATCH (rm:TypedReadMarker {{marker_key: 'scalar:' + $t}}) RETURN {projection}",
        params={"t": turn_id},
    )
    assert len(rows) == 1, rows
    return dict(rows[0])


def _edge_types(store: Any, *, subject_uuid: str) -> set[str]:
    """Every relationship type touching the subject's assertion, on either end."""

    rows = store.execute(
        "MATCH (a:TypedAssertion {subject_uuid: $s})-[r]-() RETURN DISTINCT type(r) AS t",
        params={"s": subject_uuid},
    )
    return {str(row["t"]) for row in rows}


def _candidate_state(store: Any, candidate_uuid: str) -> dict[str, Any]:
    rows = store.execute(
        "MATCH (c:Entity {uuid: $c}) RETURN c.scope AS scope, c.freshness AS freshness, "
        "c.approval_state AS approval_state, c.approval_token AS approval_token",
        params={"c": candidate_uuid},
    )
    assert rows, candidate_uuid
    return dict(rows[0])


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


@pytest.fixture
def candidate_graph(store: Any) -> Iterator[dict[str, str]]:
    """A subject, a binding candidate with a token, and the namespace fence."""

    tag = f"test-candidate-write-{uuidlib.uuid4()}"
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
        approval_token=ids["token"],
        approval_subject_uuid=ids["subject"],
        approval_erasure_epoch=0,
    )
    store.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "ON CREATE SET f.generation = 0, f.erasure_epoch = 0, f.erasing_ops = []",
        params={"ns": _NAMESPACE},
    )
    # The statement guard compares the stored claim epoch with read_epoch, and the shared
    # 'default' fence keeps whatever epoch an earlier test left, so store the live one.
    store.execute(
        "MATCH (c:Entity {uuid: $c}) SET c.approval_erasure_epoch = $epoch",
        params={"c": ids["candidate"], "epoch": read_copy_epoch(store, _NAMESPACE)},
    )
    yield ids
    _cleanup(store, tag)
    store.execute(
        "MATCH (n) WHERE n.subject_uuid STARTS WITH $t OR n.session_id = $sess "
        "DETACH DELETE n",
        params={"t": tag, "sess": "candidate:" + ids["candidate"]},
    )


@pytest.mark.online
def test_candidate_write_matches_the_record_path(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if the approval statement writes a different assertion, head, marker or edge set."""

    tag = candidate_graph["tag"]
    adapter = MemoryGraphAdapter(neo4j=store)

    # Namespace A: the production record path, one turn evidence and one assertion.
    recorded_subject = f"{tag}-recorded"
    _seed_subject(store, tag, recorded_subject, _NAMESPACE)
    turn = adapter.record_turn_evidence(
        text=_QUOTE, role="user", namespace=_NAMESPACE, source_kind="agent_quoted"
    )
    adapter._typed_assertions.record_assertion(
        TypedAssertion(
            subject_uuid=recorded_subject,
            subject_display="Apollo Service",
            attribute=_ATTRIBUTE,
            scope="",
            value_kind="count",
            unit="",
            operation="absolute",
            value=_VALUE,
            stated_span=_QUOTE,
            span_start=0,
            span_end=len(_QUOTE),
            episode_uuid=turn["turn_id"],
            valid_at=_T2,
            learned_at=_T2,
            time_basis="explicit",
            evidence_tier="user",
            perceiver_version="v1",
            namespace=_NAMESPACE,
        ), read_epoch=0
    )

    # Namespace B: the approval statement, one row with the same slot/value/quote/times.
    write = _candidate_write(
        candidate_uuid=candidate_graph["candidate"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
    )
    result = _write(
        adapter,
        candidate_uuid=candidate_graph["candidate"],
        approval_token=candidate_graph["token"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
        write=write,
        read_epoch=read_copy_epoch(store, _NAMESPACE),
    )
    assert result["status"] == "written", result

    recorded = _assertion_props(store, subject_uuid=recorded_subject)
    approved = _assertion_props(store, subject_uuid=candidate_graph["subject"])
    for key in _ASSERTION_KEYS:
        if key in IGNORED_KEYS:
            continue
        assert approved[key] == recorded[key], (key, approved[key], recorded[key])

    assert _head_props(store, subject_uuid=candidate_graph["subject"]) == _head_props(
        store, subject_uuid=recorded_subject
    )
    assert _marker_props(store, turn_id=write.turn_id) == _marker_props(
        store, turn_id=turn["turn_id"]
    )
    assert _edge_types(store, subject_uuid=candidate_graph["subject"]) == _edge_types(
        store, subject_uuid=recorded_subject
    )


@pytest.mark.online
def test_wrong_token_writes_nothing(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if a wrong approval token still writes rows or flips the candidate."""

    tag = candidate_graph["tag"]
    adapter = MemoryGraphAdapter(neo4j=store)
    before = _candidate_state(store, candidate_graph["candidate"])
    write = _candidate_write(
        candidate_uuid=candidate_graph["candidate"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
    )

    result = _write(
        adapter,
        candidate_uuid=candidate_graph["candidate"],
        approval_token=f"{tag}-wrong-token",
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
        write=write,
        read_epoch=read_copy_epoch(store, _NAMESPACE),
    )

    assert result == {"status": "not_written"}
    assert _assertion_count(store, tag) == 0
    assert _turn_evidence_count(store, tag) == 0
    assert _candidate_state(store, candidate_graph["candidate"]) == before


@pytest.mark.online
def test_non_binding_state_writes_nothing(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if a candidate that is not in the ``binding`` state is written."""

    tag = candidate_graph["tag"]
    adapter = MemoryGraphAdapter(neo4j=store)
    store.execute(
        "MATCH (c:Entity {uuid: $c}) SET c.approval_state = 'pending'",
        params={"c": candidate_graph["candidate"]},
    )
    before = _candidate_state(store, candidate_graph["candidate"])
    write = _candidate_write(
        candidate_uuid=candidate_graph["candidate"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
    )

    result = _write(
        adapter,
        candidate_uuid=candidate_graph["candidate"],
        approval_token=candidate_graph["token"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
        write=write,
        read_epoch=read_copy_epoch(store, _NAMESPACE),
    )

    assert result == {"status": "not_written"}
    assert _assertion_count(store, tag) == 0
    assert _turn_evidence_count(store, tag) == 0
    assert _candidate_state(store, candidate_graph["candidate"]) == before


@pytest.mark.online
def test_deleted_subject_writes_nothing(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if a merged-away subject still receives rows."""

    tag = candidate_graph["tag"]
    adapter = MemoryGraphAdapter(neo4j=store)
    store.execute(
        "MATCH (n:Entity {uuid: $s}) DETACH DELETE n",
        params={"s": candidate_graph["subject"]},
    )
    before = _candidate_state(store, candidate_graph["candidate"])
    write = _candidate_write(
        candidate_uuid=candidate_graph["candidate"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
    )

    result = _write(
        adapter,
        candidate_uuid=candidate_graph["candidate"],
        approval_token=candidate_graph["token"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
        write=write,
        read_epoch=read_copy_epoch(store, _NAMESPACE),
    )

    assert result == {"status": "not_written"}
    assert _assertion_count(store, tag) == 0
    assert _turn_evidence_count(store, tag) == 0
    assert _candidate_state(store, candidate_graph["candidate"]) == before


@pytest.mark.online
def test_marker_and_epoch_move_fence_the_write(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if an ErasureMarker on the subject or a bumped epoch does not fence the write."""

    tag = candidate_graph["tag"]
    adapter = MemoryGraphAdapter(neo4j=store)
    write = _candidate_write(
        candidate_uuid=candidate_graph["candidate"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
    )
    epoch = read_copy_epoch(store, _NAMESPACE)

    store.execute(
        "CREATE (:ErasureMarker {namespace_key: $ns, subject_uuid: $s, op_id: $op, test_tag: $t})",
        params={
            "ns": _NAMESPACE, "s": candidate_graph["subject"],
            "op": f"{tag}-op", "t": tag,
        },
    )
    marked = _write(
        adapter,
        candidate_uuid=candidate_graph["candidate"],
        approval_token=candidate_graph["token"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
        write=write,
        read_epoch=epoch,
    )
    assert marked == {"status": "fenced", "reason": "source_marked"}
    assert _assertion_count(store, tag) == 0
    assert _turn_evidence_count(store, tag) == 0

    store.execute(
        "MATCH (m:ErasureMarker {subject_uuid: $s}) DETACH DELETE m",
        params={"s": candidate_graph["subject"]},
    )
    store.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "SET f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1",
        params={"ns": _NAMESPACE},
    )
    moved = _write(
        adapter,
        candidate_uuid=candidate_graph["candidate"],
        approval_token=candidate_graph["token"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
        write=write,
        read_epoch=epoch,
    )
    assert moved == {"status": "fenced", "reason": "epoch_moved"}
    assert _assertion_count(store, tag) == 0
    assert _turn_evidence_count(store, tag) == 0


@pytest.mark.online
def test_success_writes_rows_flips_candidate_and_refuses_a_second_call(
    store: Any, candidate_graph: dict[str, str]
) -> None:
    """Fails if the rows, the candidate flip, the edges, or the retry refusal differ."""

    tag = candidate_graph["tag"]
    adapter = MemoryGraphAdapter(neo4j=store)
    write = _candidate_write(
        candidate_uuid=candidate_graph["candidate"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
    )
    epoch = read_copy_epoch(store, _NAMESPACE)

    result = _write(
        adapter,
        candidate_uuid=candidate_graph["candidate"],
        approval_token=candidate_graph["token"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
        write=write,
        read_epoch=epoch,
    )

    assert result["status"] == "written", result
    assert len(result["assertion_ids"]) == len(write.rows) == 1
    assert _assertion_count(store, tag) == 1
    assert _turn_evidence_count(store, tag) == 1

    state = _candidate_state(store, candidate_graph["candidate"])
    assert state["scope"] == "CANDIDATE"
    assert state["approval_state"] == "done"

    edges = _edge_types(store, subject_uuid=candidate_graph["subject"])
    assert {"CURRENT", "HAS_VERSION", "FOUNDS", "HAS_ASSERTION"} <= edges
    assert _count(
        store,
        "MATCH (a:TypedAssertion {subject_uuid: $s}) WHERE a.projection_pending = true "
        "RETURN count(a) AS c",
        s=candidate_graph["subject"],
    ) == 1

    again = _write(
        adapter,
        candidate_uuid=candidate_graph["candidate"],
        approval_token=candidate_graph["token"],
        namespace=_NAMESPACE,
        subject_uuid=candidate_graph["subject"],
        write=write,
        read_epoch=epoch,
    )
    assert again == {"status": "not_written"}
    assert _assertion_count(store, tag) == 1
    assert _turn_evidence_count(store, tag) == 1
