"""Live FalkorDBLite tests for READY-with-receipt as one atomic command (#469 Phase 4a).

Mirrors tests/test_replay_p4a_ready_online.py (Neo4j only) plus a forced receipt failure:
on FalkorDB the READY write and the receipt write are one command, so a receipt error rolls
the READY write back too.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure import episode_lifecycle_ready as ready_module
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import FenceLost

pytestmark = pytest.mark.online

WORKER = "worker-p4a"
D = "a" * 64
E = "b" * 64
CAP = "capture-one"


@pytest.fixture
def repo(tmp_path: Path) -> Iterator[FalkorLiteRepository]:
    pytest.importorskip("redislite.falkordb_client")
    store = FalkorLiteRepository(tmp_path / "ready-receipt.rdb")
    try:
        yield store
    finally:
        store.close()


@pytest.fixture
def graph(repo: FalkorLiteRepository) -> MemoryGraphAdapter:
    adapter = MemoryGraphAdapter(neo4j=repo)
    adapter.bootstrap_phase_one()
    return adapter


def _setup(repo: Any, graph: MemoryGraphAdapter, pending: str | None = CAP) -> dict[str, Any]:
    suffix = uuid4().hex[:12]
    ns = f"p4a-{suffix}"
    q = graph.create_pending_episode(
        episode_uuid=f"p4a-q-{suffix}", name=f"p4a-{suffix}", content=f"p4a probe {suffix}",
        session_id=f"s-{suffix}", user_id="u", source="unit-test", source_confidence=0.5,
        namespace=ns,
    )
    twin = f"p4a-t-{suffix}"
    repo.execute(
        "CREATE (:Episodic {uuid: $t, namespace: $ns, group_id: $ns, "
        "ingest_graphiti_pending_capture_id: $cap, ingest_graphiti_replay_outcome: 'unavailable', "
        "ingest_graphiti_replay_reason: 'pending_finalize'})",
        params={"t": twin, "ns": ns, "cap": pending},
    )
    claimed = graph.claim_pending_episode(q, max_attempts=10, worker_id=WORKER, lease_seconds=60)
    assert claimed is not None
    return {"ns": ns, "q": q, "twin": twin, "started": claimed["processing_started_at"], "graph": graph}


def _fields(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "outcome": "complete", "unavailable_reason": None, "observation_sha256": D,
        "observation_schema_id": "graphiti-observation_1", "effective_inputs_sha256": E,
        "finalize_universe_sha256": E, "source_revision_sha256": D,
        "stage_contract_version": "c1", "graphiti_build": "g", "model_identities": ["m"],
        "model_contract_sha256": D, "prompt_bundle_sha256": D, "menhir_build": "1",
        "candidate_scope": "graphiti-job", "output_sha256": E,
    }
    base.update(over)
    return base


def _ready(
    s: dict[str, Any], *, capture_id: str | None = CAP, epoch: int = 0, started: Any = None,
    **f: Any,
) -> str:
    return s["graph"].mark_episode_ready_with_receipt(
        s["q"], worker_id=WORKER, claim_started_at=s["started"] if started is None else started,
        twin_uuid=s["twin"], namespace=s["ns"], gate_epoch=epoch, capture_id=capture_id,
        receipt_fields=_fields(**f), resolved_episode_uuid=s["twin"], nodes_touched=1,
        edges_touched=2,
    )


def _state(repo: Any, s: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    q = repo.execute(
        "MATCH (n:Episodic {uuid: $u}) RETURN n.processing_state AS state, "
        "n.resolved_episode_uuid AS resolved", params={"u": s["q"]},
    )[0]
    t = repo.execute(
        "MATCH (n:Episodic {uuid: $u}) RETURN n.ingest_graphiti_replay_outcome AS outcome, "
        "n.ingest_graphiti_replay_reason AS reason, n.ingest_graphiti_observation_sha256 AS obs, "
        "n.ingest_graphiti_source_revision_sha256 AS src", params={"u": s["twin"]},
    )[0]
    return dict(q), dict(t)


def _seal(repo: Any, ns: str) -> None:
    repo.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "ON CREATE SET f.generation = 0, f.erasure_epoch = 0 "
        "SET f.erasure_epoch = 1, f.erasing_ops = ['op-p4a']",
        params={"ns": ns},
    )


def test_erasure_sealed_between_publish_and_ready_is_fenced_and_writes_nothing(
    repo: FalkorLiteRepository, graph: MemoryGraphAdapter
) -> None:
    s = _setup(repo, graph)
    _seal(repo, s["ns"])
    with pytest.raises(FenceLost):
        _ready(s, epoch=0)
    q, t = _state(repo, s)
    assert q["state"] == "ENRICHING" and q["resolved"] is None
    assert t == {"outcome": "unavailable", "reason": "pending_finalize", "obs": None, "src": None}


def test_stale_claim_instant_cannot_write_ready_or_the_receipt(
    repo: FalkorLiteRepository, graph: MemoryGraphAdapter
) -> None:
    s = _setup(repo, graph)
    stale = s["started"]
    assert graph.force_release_episode_lease(s["q"], max_attempts=10)
    again = graph.claim_pending_episode(s["q"], max_attempts=10, worker_id=WORKER, lease_seconds=60)
    assert again is not None and str(again["processing_started_at"]) != str(stale)

    assert _ready(s, started=stale) == "not_owner"
    q, t = _state(repo, s)
    assert q["state"] == "ENRICHING"
    assert t["reason"] == "pending_finalize" and t["src"] is None

    assert _ready(s, started=again["processing_started_at"]) == "ready"
    q, t = _state(repo, s)
    assert q["state"] == "READY" and t["outcome"] == "complete"


def test_a_different_capture_id_is_unavailable_finalize_interrupted(
    repo: FalkorLiteRepository, graph: MemoryGraphAdapter
) -> None:
    s = _setup(repo, graph)
    assert _ready(s, capture_id="another-claims-capture") == "ready"
    q, t = _state(repo, s)
    assert q["state"] == "READY"
    assert t["outcome"] == "unavailable" and t["reason"] == "finalize_interrupted"
    assert t["obs"] is None and t["src"] == D


def test_a_matching_capture_id_with_a_complete_capture_is_reusable(
    repo: FalkorLiteRepository, graph: MemoryGraphAdapter
) -> None:
    s = _setup(repo, graph)
    assert _ready(s) == "ready"
    q, t = _state(repo, s)
    assert q["state"] == "READY" and q["resolved"] == s["twin"]
    assert t == {"outcome": "complete", "reason": None, "obs": D, "src": D}


def test_an_incomplete_capture_is_unavailable_with_its_reason(
    repo: FalkorLiteRepository, graph: MemoryGraphAdapter
) -> None:
    s = _setup(repo, graph)
    assert _ready(s, unavailable_reason="candidates_incomplete", observation_sha256=None) == "ready"
    _q, t = _state(repo, s)
    assert t["outcome"] == "unavailable" and t["reason"] == "candidates_incomplete" and t["obs"] is None


def test_a_forced_receipt_failure_rolls_the_ready_write_back(
    repo: FalkorLiteRepository, graph: MemoryGraphAdapter, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On the old two-command code the READY write committed first, then the receipt statement
    # failed, leaving the queue READY with no receipt. Now both travel in one command, so the
    # division by zero rolls the READY write back too.
    s = _setup(repo, graph)
    repo.execute("MATCH (t:Episodic {uuid: $u}) SET t.div = 0", params={"u": s["twin"]})
    original = ready_module._ready_twin_cypher

    def broken() -> str:
        return original().replace(
            "SET ",
            "SET t.ingest_graphiti_replay_outcome = 'half', t.boom = 1 / t.div, ",
        )

    monkeypatch.setattr(ready_module, "_ready_twin_cypher", broken)
    with pytest.raises(Exception) as caught:
        _ready(s)
    assert not isinstance(caught.value, FenceLost)
    assert "Division by zero" in str(caught.value)
    q, t = _state(repo, s)
    assert q["state"] == "ENRICHING" and q["resolved"] is None
    assert t == {"outcome": "unavailable", "reason": "pending_finalize", "obs": None, "src": None}
