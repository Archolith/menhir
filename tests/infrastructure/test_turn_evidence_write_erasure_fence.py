"""Offline contract tests for write_turn_evidence under the erasure fence.

The offline part asserts the write admission refuses an in-flight erase, the generated Cypher refuses
a marked turn, and evidence_generation is stamped only on ON CREATE. The online neighbours (live Neo4j/FalkorDB) are
marked ``online`` and run only with --run-online.
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

import pytest

from menhir.domain.erased_keys import TURN_KEY, erased_record_key
from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.infrastructure.base.graph_writes import write_turn_evidence
from menhir.infrastructure.erasure_fence_cypher import fence_idle_cypher, marker_native_match_cypher
from menhir.infrastructure.turn_evidence_repository import TurnEvidenceRepository

pytestmark = pytest.mark.unit

_BASE_PARAMS: dict[str, Any] = {
    "turn_key": "turn-key-1",
    "operation_id": "turn-evidence:turn-key-1",
    "namespace_key": "default",
    "role": "user",
    "declarant": "user",
    "text": "I own three lenses",
    "session_id": None,
    "occurred_at": None,
    "namespace": "default",
    "source_kind": "unknown",
    "source_id": None,
    "source_client": None,
    "hook_version": None,
    "cwd": None,
    "transcript_path": None,
    "triage_reason": [],
    "triage_version": None,
    "prompt_length": 19,
    "prompt_hash": "x" * 64,
    "prompt_id": None,
    "metadata_json": "{}",
}


_WRITE = "MERGE (t:TurnEvidence"


class _FakeExecute:
    """The store: ``rows`` answer the turn write, ``erasing`` the admission's fence recheck."""

    def __init__(self, rows: list[dict[str, Any]] | None = None, *, erasing: int = 0) -> None:
        self.rows = list(rows or [])
        self.erasing = erasing
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        raise AssertionError(f"sent outside the admission's transaction: {query}")

    def answer(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, params or {}))
        if _WRITE in query:
            return list(self.rows)
        return [{"erasing_ops": self.erasing}] if "erasing_ops" in query else []

    def execute_write(self, work: Any) -> Any:
        return work(_FakeTransaction(self))

    def writes(self) -> list[str]:
        return [query for query, _ in self.calls if _WRITE in query]


class _FakeTransaction:
    """The admission's transaction, an object of its own as on Neo4j."""

    def __init__(self, store: _FakeExecute) -> None:
        self._store = store

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kwargs: Any
    ) -> list[dict[str, Any]]:
        return self._store.answer(query, params)


def _call_write(fake: _FakeExecute, rows: list[dict[str, Any]] | None = None) -> _FakeExecute:
    fake.rows = list(rows or [{"turn_id": "t"}])
    write_turn_evidence(
        fake,
        now_expression="datetime()",
        turn_id_expression="randomUuid()",
        occurred_at_expression="CASE WHEN $occurred_at IS NULL THEN null ELSE datetime($occurred_at) END",
        params=dict(_BASE_PARAMS),
    )
    return fake


def _on_match_segment(query: str) -> str:
    return query[query.index("ON MATCH SET"):query.index("RETURN")]


def _create_segment(query: str) -> str:
    return query[query.index("ON CREATE SET"):query.index("ON MATCH SET")]


def test_admission_refuses_an_in_flight_erase_before_the_write() -> None:
    fake = _FakeExecute(erasing=1)
    with pytest.raises(ErasedWriteRefusedError) as refused:
        _call_write(fake)
    assert (refused.value.code, refused.value.permanent) == ("erase_in_progress", False)
    assert fake.writes() == []
    query = _call_write(_FakeExecute()).writes()[0]
    assert fence_idle_cypher("f") not in query
    assert "SET f.lock_nonce" in query


def test_query_refuses_a_marked_turn() -> None:
    query = _call_write(_FakeExecute()).writes()[0]
    assert "OPTIONAL MATCH (t0:TurnEvidence {turn_key: $turn_key})" in query
    assert "WITH f, t0" in query
    assert marker_native_match_cypher("t0", "_em", id_prop="turn_id") in query
    assert "OPTIONAL MATCH (_em:ErasureMarker {subject_uuid: t0.turn_id})" in query
    assert "WITH f, _em WHERE _em IS NULL" in query
    assert "_tk" not in query
    assert query.index("OPTIONAL MATCH (t0:TurnEvidence") < query.index(
        "OPTIONAL MATCH (_em:ErasureMarker"
    )
    assert query.index("WITH f, _em WHERE _em IS NULL") < query.index(
        "MERGE (t:TurnEvidence"
    )

def test_record_turn_evidence_writes_nothing_while_erase_in_flight() -> None:
    fake = _FakeExecute(erasing=1)
    with pytest.raises(ErasedWriteRefusedError):
        TurnEvidenceRepository(fake).record_turn_evidence(
            text="I own three lenses", namespace="default"
        )
    assert fake.writes() == []


def test_admission_checks_the_stored_turn_key_against_erased_records() -> None:
    fake = _FakeExecute()
    _call_write(fake)
    [looked_up] = [p["record_keys"] for _, p in fake.calls if "record_keys" in p]
    assert looked_up == [erased_record_key(TURN_KEY, _BASE_PARAMS["turn_key"])]


@pytest.mark.parametrize(
    ("namespace", "locked"),
    [(None, "default"), ("", "default"), ("  ", "default"), ("default", "default"), (" proj ", "proj")],
)
def test_the_admission_locks_the_namespace_the_turn_is_written_to(
    namespace: str | None, locked: str
) -> None:
    fake = _FakeExecute([{"turn_id": "t", "created": True}])
    TurnEvidenceRepository(fake).record_turn_evidence(text="I own three lenses", namespace=namespace)
    keys = [params["namespace_key"] for _, params in fake.calls if "namespace_key" in params]
    assert len(keys) == 3  # the fence lock, the recheck and the write
    assert set(keys) == {locked}


def test_a_write_that_returns_no_row_is_a_permanent_refusal() -> None:
    fake = _FakeExecute([])
    with pytest.raises(ErasedWriteRefusedError) as refused:
        TurnEvidenceRepository(fake).record_turn_evidence(
            text="I own three lenses", namespace="default"
        )
    assert (refused.value.reason, refused.value.permanent) == ("source_marked", True)
    assert "ErasureMarker" in fake.writes()[0]


def test_re_record_keeps_original_evidence_generation() -> None:
    query = _call_write(_FakeExecute()).writes()[0]
    assert "t.evidence_generation = f.generation" in _create_segment(query)
    assert "t.evidence_generation = f.generation" not in _on_match_segment(query)


# -----------------------------------------------------------------------------------------------
# Online neighbours: live Neo4j/FalkorDB, run only with --run-online.
# -----------------------------------------------------------------------------------------------

@pytest.fixture(params=["neo4j", "falkor"])
def evidence_repo(
    request: pytest.FixtureRequest, tmp_path
) -> Any:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
    else:
        pytest.importorskip("redislite.falkordb_client")
        from menhir.infrastructure.falkor import FalkorLiteRepository

        repo = FalkorLiteRepository(tmp_path / "turn_evidence_fence.rdb")
        try:
            yield repo
        finally:
            repo.close()


def _record(repo: Any, **kwargs: Any) -> dict[str, Any]:
    # Engine dispatch (Neo4j datetime()/randomUuid() vs FalkorDB params) lives in the backend
    # factory; calling TurnEvidenceRepository directly would send Neo4j-only Cypher to FalkorDB.
    from menhir.infrastructure.graph_backend import build_graph_backend

    return build_graph_backend(repo).turn_evidence().record_turn_evidence(**kwargs)


def _turn_rows(repo: Any, namespace: str) -> list[dict[str, Any]]:
    return repo.execute(
        "MATCH (t:TurnEvidence {namespace: $ns}) "
        "RETURN t.turn_id AS turn_id, t.turn_key AS turn_key, t.text AS text, "
        "t.evidence_generation AS evidence_generation",
        {"ns": namespace},
    )


@pytest.mark.online
def test_erase_in_flight_refuses_write(evidence_repo: Any) -> None:
    namespace = f"fence-{uuid4().hex}"
    evidence_repo.execute(
        "CREATE (f:EvidenceNamespaceFence {namespace_key: $namespace, generation: 0, erasing_ops: [$op]})",
        {"namespace": namespace, "op": "erase-1"},
    )
    with pytest.raises(ErasedWriteRefusedError) as refused:
        _record(evidence_repo, text="must not persist", namespace=namespace)
    assert not refused.value.permanent
    assert _turn_rows(evidence_repo, namespace) == []


@pytest.mark.online
def test_marked_turn_re_record_refused_and_text_unchanged(evidence_repo: Any) -> None:
    namespace = f"fence-{uuid4().hex}"
    turn_key = f"turn-key-{uuid4().hex}"
    first = _record(
        evidence_repo, text="original text", namespace=namespace, turn_key=turn_key
    )
    assert first["created"] is True and first["turn_id"]
    rows = _turn_rows(evidence_repo, namespace)
    assert len(rows) == 1
    stored_key, turn_id_x = rows[0]["turn_key"], rows[0]["turn_id"]
    assert stored_key and turn_id_x == first["turn_id"]
    evidence_repo.execute(
        "CREATE (:ErasureMarker {subject_uuid: $s})", {"s": turn_id_x}
    )
    with pytest.raises(ErasedWriteRefusedError) as refused:
        _record(evidence_repo, text="must not replace", namespace=namespace, turn_key=turn_key)
    assert refused.value.permanent
    rows = _turn_rows(evidence_repo, namespace)
    assert len(rows) == 1
    assert rows[0]["turn_id"] == turn_id_x
    assert rows[0]["turn_key"] == stored_key
    assert rows[0]["text"] == "original text"


@pytest.mark.online
def test_re_record_after_generation_bump_keeps_old_evidence_generation(
    evidence_repo: Any,
) -> None:
    namespace = f"fence-{uuid4().hex}"
    turn_key = f"turn-key-{uuid4().hex}"
    first = _record(
        evidence_repo, text="generation text", namespace=namespace, turn_key=turn_key
    )
    assert first["created"] is True and first["turn_id"]
    rows = _turn_rows(evidence_repo, namespace)
    assert len(rows) == 1
    old_generation = rows[0]["evidence_generation"]
    assert old_generation == 0
    bumped = evidence_repo.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "SET f.generation = coalesce(f.generation, 0) + 1 "
        "RETURN f.generation AS generation",
        {"ns": namespace},
    )
    assert bumped and bumped[0]["generation"] == old_generation + 1
    again = _record(
        evidence_repo, text="generation text", namespace=namespace, turn_key=turn_key
    )
    assert again["created"] is False
    assert again["turn_id"] == first["turn_id"]
    rows = _turn_rows(evidence_repo, namespace)
    assert len(rows) == 1
    assert rows[0]["evidence_generation"] == old_generation


@pytest.mark.online
def test_happy_path_writes_turn_evidence(evidence_repo: Any) -> None:
    namespace = f"fence-{uuid4().hex}"
    result = _record(evidence_repo, text="happy path text", namespace=namespace)
    assert result["created"] is True
    assert result["turn_id"]
    assert result["recorded_at"]
    rows = _turn_rows(evidence_repo, namespace)
    assert len(rows) == 1
    assert rows[0]["turn_id"] == result["turn_id"]
    assert rows[0]["turn_key"]
    assert rows[0]["text"] == "happy path text"
    assert rows[0]["evidence_generation"] == 0
