"""Online FalkorDB tests for subqueries that no other FalkorDB test runs.

Covers the scalar evaluation receipt, the counting sweep subjects, the guarded-turn admission audit
write and the scalar-state purge, each on a real embedded FalkorDB file with the installed indexes.
``scripts/falkor_query_coverage.py`` is the CI check that found them.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.falkor_instant import encode_instant

pytestmark = pytest.mark.online

_SCALAR_NS = "unex-subqueries-scalar"
_SCALAR_OTHER_NS = "unex-subqueries-scalar-other"
_COUNTING_NS = "unex-subqueries-counting"
_COUNTING_OTHER_NS = "unex-subqueries-counting-other"
_GUARD_TURN_NS = "unex-subqueries-guard-turn"
_GUARD_AUDIT_NS = "unex-subqueries-guard-audit"
_PURGE_NS = "unex-subqueries-purge"


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[Any]:
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository
    from tests._falkor_indexes import build_installed_indexes

    repository = FalkorLiteRepository(
        tmp_path / "unexercised_subqueries.rdb",
        database="menhir_falkor_unexercised_subqueries_test",
    )
    try:
        build_installed_indexes(repository)
        yield repository
    finally:
        repository.close(force=True)


def _row_uuids(rows: list[dict[str, Any]]) -> list[str]:
    return [str(row["uuid"]) for row in rows]


def _count(repo: Any, query: str) -> int:
    return int(repo.execute(query)[0]["c"])


def _seed_turn_evidence(repo: Any, turn_id: str, *, namespace: str, recorded_at: str) -> None:
    repo.execute(
        """
        CREATE (t:TurnEvidence {
            turn_id: $turn_id, role: 'user', declarant: 'user',
            text: $text, recorded_at: $recorded_at, namespace: $ns
        })
        """,
        params={
            "turn_id": turn_id,
            "text": f"turn {turn_id}",
            "recorded_at": recorded_at,
            "ns": namespace,
        },
    )


def _seed_assertions(repo: Any, ns: str, rows: list[tuple[str, str, str, int, str, str, str]]) -> None:
    """(id, namespace, episode, claim_ordinal, operation, subject, perceiver_version) per row."""
    repo.execute(
        """
        UNWIND $rows AS r
        CREATE (a:TypedAssertion {assertion_id: r.id, namespace: r.ns, episode_uuid: r.ep,
                                  claim_ordinal: r.ord, operation: r.op, subject_uuid: r.subj,
                                  perceiver_version: r.pv, attribute: 'gym_visit_count',
                                  subject_display: 'me', scope: '', unit: '', value_json: '1',
                                  stated_span: r.id, span_start: 0})
        CREATE (:TypedAssertionHead {head_key: r.id})-[:CURRENT]->(a)
        """,
        {"rows": [{"id": f"{ns}:{i}", "ns": n, "ep": e, "ord": o, "op": op, "subj": s, "pv": pv}
                  for i, n, e, o, op, s, pv in rows]},
    )


def test_advance_scalar_cursor_stamps_only_the_matching_turn(repo: Any) -> None:
    """The evaluated receipt stamps the matching turn only, and the cursor still advances."""
    from menhir.infrastructure.falkor_backend.misc import FalkorPersonalMemoryRepository
    from menhir.infrastructure.falkor_backend.turn_evidence import (
        FalkorTurnEvidenceRepository,
    )

    matched_at = datetime(2026, 8, 1, 9, 0, tzinfo=UTC)
    later_at = datetime(2026, 8, 1, 10, 0, tzinfo=UTC)
    perceiver_version = "perceiver-scalar-receipt"
    at = encode_instant(datetime(2026, 8, 2, tzinfo=UTC))
    matched_instant = encode_instant(matched_at)

    _seed_turn_evidence(repo, "eval-turn-match", namespace=_SCALAR_NS, recorded_at=matched_instant)
    _seed_turn_evidence(
        repo, "eval-turn-later", namespace=_SCALAR_NS, recorded_at=encode_instant(later_at)
    )
    # Same recorded time as the matching turn, so only the namespace scope excludes it.
    _seed_turn_evidence(
        repo, "eval-turn-other", namespace=_SCALAR_OTHER_NS, recorded_at=matched_instant
    )

    FalkorPersonalMemoryRepository(repo).advance_scalar_cursor(
        _SCALAR_NS,
        cursor_at=matched_instant,
        cursor_uuid="eval-turn-match",
        perceiver_version=perceiver_version,
        at=at,
        evaluated=[
            {
                "turn_id": "eval-turn-match",
                "recorded_at": matched_instant,
                "inputs_sha256": "a" * 64,
            },
            # recorded_at differs from the stored one.
            {
                "turn_id": "eval-turn-later",
                "recorded_at": matched_instant,
                "inputs_sha256": "b" * 64,
            },
            # The other namespace's turn.
            {
                "turn_id": "eval-turn-other",
                "recorded_at": matched_instant,
                "inputs_sha256": "c" * 64,
            },
        ],
    )

    rows = repo.execute(
        """
        MATCH (t:TurnEvidence)
        RETURN t.turn_id AS turn_id, t.namespace AS ns,
               t.scalar_evaluated_perceiver_version AS pv,
               t.scalar_evaluated_inputs_sha256 AS inputs_sha256,
               t.scalar_evaluated_receipt_version AS receipt_version,
               t.scalar_evaluated_at AS evaluated_at
        """
    )
    stamped = {
        (str(row["turn_id"]), str(row["ns"])): (
            row["pv"],
            row["inputs_sha256"],
            row["receipt_version"],
            row["evaluated_at"],
        )
        for row in rows
    }
    assert stamped == {
        ("eval-turn-match", _SCALAR_NS): (perceiver_version, "a" * 64, 1, at),
        ("eval-turn-later", _SCALAR_NS): (None, None, None, None),
        ("eval-turn-other", _SCALAR_OTHER_NS): (None, None, None, None),
    }

    # The batch load reads the same cursor store: only the turn past it comes back.
    turns = FalkorTurnEvidenceRepository(repo)
    assert _row_uuids(
        turns.load_next_scalar_evidence_batch(
            _SCALAR_NS, perceiver_version=perceiver_version, limit=50
        )
    ) == ["eval-turn-later"]


def test_counting_sweep_subjects_falkor_pages_occurrence_and_counted_view_subjects(
    repo: Any,
) -> None:
    """Paging, occurrence subjects and counted View subjects behave as the Neo4j fence test."""
    from menhir.infrastructure.falkor_backend import FalkorBackend

    ns, other = _COUNTING_NS, _COUNTING_OTHER_NS
    _seed_assertions(repo, ns, [
        ("o1", ns, "t1", 1, "occurrence", "s1", "v1"),
        ("o2", ns, "t2", 1, "occurrence", "s2", "v1"),
        ("o2b", ns, "t3", 1, "occurrence", "s2", "v1"),               # same subject twice -> once
        ("o3", ns, "t4", 1, "occurrence", "s3", "v1"),
        ("o-other", other, "t1", 1, "occurrence", "s0", "v1"),        # other namespace
        ("o-scalar", ns, "t1", 0, "occurrence", "s9", "v1"),          # not the counting lane
    ])
    repo.execute(
        """
        UNWIND $views AS v
        CREATE (:Entity {view_kind: 'scalar_state', group_id: $ns, view_subject_uuid: v.subj,
                         scalar_basis: v.basis, view_current: v.cur, name: 'sweep-view'})
        """,
        {"ns": ns, "views": [
            {"subj": "s4", "basis": "counted", "cur": True},          # returned
            {"subj": "s5", "basis": "stated", "cur": True},           # not counted
            {"subj": "s6", "basis": "counted", "cur": False},         # superseded
        ]},
    )

    turns = FalkorBackend(repo).turn_evidence()
    first = turns.counting_sweep_subjects(ns, limit=2)
    second = turns.counting_sweep_subjects(ns, limit=2, after="s2")
    third = turns.counting_sweep_subjects(ns, limit=2, after="s4")
    assert first == ["s1", "s2"]
    assert second == ["s3", "s4"]
    assert third == []
    assert turns.counting_sweep_subjects(ns, limit=50) == ["s1", "s2", "s3", "s4"]


def _denial(subject: str, namespace: str, turn_id: str | None) -> dict[str, Any]:
    return {"subject": subject, "namespace": namespace, "requested_source": "user",
            "effective_source": "agent", "granted": False, "turn_evidence_uuid": turn_id,
            "reason": "denied"}


def _audits(repo: Any, namespace: str) -> list[dict[str, Any]]:
    return repo.execute(
        "MATCH (n:Entity {view_kind: 'admission_audit', group_id: $ns}) "
        "RETURN n.turn_evidence_uuid AS turn ORDER BY n.uuid",
        params={"ns": namespace},
    )


def test_guarded_turn_write_stores_a_live_turn_id_from_another_namespace(repo: Any) -> None:
    """The turn is live in its own namespace while the audit is written in another one."""
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

    turn = "guard-live-turn"
    _seed_turn_evidence(
        repo, turn, namespace=_GUARD_TURN_NS,
        recorded_at=encode_instant(datetime(2026, 8, 1, 9, 0, tzinfo=UTC)),
    )

    adapter = MemoryGraphAdapter(neo4j=repo)
    result = adapter.record_admission_audit(**_denial("guard-user", _GUARD_AUDIT_NS, turn))

    assert result["created"] is True
    assert result["turn_evidence_uuid_recorded"] is True
    assert [row["turn"] for row in _audits(repo, _GUARD_AUDIT_NS)] == [turn]


def test_guarded_turn_write_keeps_the_record_when_the_turn_does_not_exist(repo: Any) -> None:
    """No TurnEvidence has the id, so the fence keys are empty and the id is never stored."""
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

    adapter = MemoryGraphAdapter(neo4j=repo)
    result = adapter.record_admission_audit(
        **_denial("guard-user", _GUARD_AUDIT_NS, "guard-absent")
    )

    assert result["created"] is True
    assert result["turn_evidence_uuid_recorded"] is False
    assert [row["turn"] for row in _audits(repo, _GUARD_AUDIT_NS)] == [None]


def test_guarded_turn_write_drops_the_id_when_the_turn_is_gone_at_write_time(
    repo: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard runs but finds no live turn, so the record is kept without the id."""
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

    adapter = MemoryGraphAdapter(neo4j=repo)
    # The turn read and the write share one call, so the fence keys are pinned by hand.
    monkeypatch.setattr(adapter._views, "_turn_fence_keys", lambda _turn: [_GUARD_TURN_NS])

    result = adapter.record_admission_audit(**_denial("guard-user", _GUARD_AUDIT_NS, "guard-gone"))

    assert result["created"] is True
    assert result["turn_evidence_uuid_recorded"] is False
    assert [row["turn"] for row in _audits(repo, _GUARD_AUDIT_NS)] == [None]


def test_purge_scalar_state_nodes_falkor_deletes_the_whole_footprint(repo: Any) -> None:
    """The operator purge clears every scalar-state kind of node and keeps the survivors."""
    from menhir.infrastructure.falkor_backend import FalkorBackend

    ns = _PURGE_NS
    _seed_assertions(repo, ns, [
        ("p1", ns, "ep-1", 0, "occurrence", "s1", "v1"),
        ("p2", ns, "ep-2", 0, "occurrence", "s2", "v1"),
    ])
    repo.execute(
        """
        CREATE (:AssertionRebind {rebind_key: 'u6f-rebind'})
        CREATE (:ScalarReconcile {receipt_key: 'u6f-receipt'})
        CREATE (:ScalarProjectionRepair {repair_key: 'u6f-repair'})
        CREATE (:Entity {view_kind: 'scalar_state', uuid: 'u6f-view-current', name: 'v2'})
        CREATE (:Entity {view_kind: 'scalar_state', uuid: 'u6f-view-old', name: 'v1'})
        CREATE (:Entity {view_kind: 'scalar_history', uuid: 'u6f-view-history', name: 'h'})
        CREATE (:TypedReadMarker {marker_key: 'scalar:u6f-ep'})
        CREATE (:ScalarConsolidationWatermark {group_id: $ns})
        CREATE (:CountingConsolidationWatermark {group_id: $ns})
        CREATE (:TypedReadMarker {marker_key: 'event:u6f-ep'})
        CREATE (:Entity {uuid: 'u6f-entity', name: 'ordinary entity'})
        CREATE (:Episodic {uuid: 'u6f-episodic', name: 'ordinary episode'})
        """,
        params={"ns": ns},
    )

    out = FalkorBackend(repo).typed_assertions().purge_scalar_state_nodes()

    assert out == {
        "assertions": 2,
        "heads": 2,
        "rebinds": 1,
        "receipts": 1,
        "projection_repairs": 1,
        "views": 3,
        "read_markers": 1,
        "watermarks": 2,
    }
    for label in (
        "TypedAssertion",
        "TypedAssertionHead",
        "AssertionRebind",
        "ScalarReconcile",
        "ScalarProjectionRepair",
        "ScalarConsolidationWatermark",
        "CountingConsolidationWatermark",
    ):
        assert _count(repo, f"MATCH (n:{label}) RETURN count(n) AS c") == 0, label
    assert _count(repo, "MATCH (v:Entity {view_kind: 'scalar_state'}) RETURN count(v) AS c") == 0
    assert _count(repo, "MATCH (v:Entity {view_kind: 'scalar_history'}) RETURN count(v) AS c") == 0
    # Only the event: marker is left, so the scalar: marker went with the assertions.
    assert _count(repo, "MATCH (m:TypedReadMarker) RETURN count(m) AS c") == 1
    assert _count(
        repo, "MATCH (m:TypedReadMarker {marker_key: 'event:u6f-ep'}) RETURN count(m) AS c"
    ) == 1
    assert _count(repo, "MATCH (e:Entity {uuid: 'u6f-entity'}) RETURN count(e) AS c") == 1
    assert _count(repo, "MATCH (e:Episodic {uuid: 'u6f-episodic'}) RETURN count(e) AS c") == 1
