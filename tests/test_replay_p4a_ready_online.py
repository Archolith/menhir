"""Live-Neo4j tests for the READY-with-receipt transaction (#469 Phase 4a).

Run with:  MENHIR_TEST_NEO4J_URI=bolt://127.0.0.1:17962 pytest --run-online -m online tests/test_replay_p4a_ready_online.py
"""

from __future__ import annotations

import threading
import time
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.erasure_fence import fence_lock_cypher
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import FenceLost

pytestmark = [pytest.mark.online]

WORKER = "worker-p4a"
D = "a" * 64
E = "b" * 64
CAP = "capture-one"


@pytest.fixture
def graph(test_neo4j_repo: Any) -> MemoryGraphAdapter:
    adapter = MemoryGraphAdapter(neo4j=test_neo4j_repo)
    adapter.bootstrap_phase_one()
    return adapter


@pytest.fixture
def namespaces(test_neo4j_repo: Any):
    created: list[str] = []
    yield created
    for ns in created:
        test_neo4j_repo.execute("MATCH (n:Episodic {namespace: $ns}) DETACH DELETE n", params={"ns": ns})
        test_neo4j_repo.execute(
            "MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}) DETACH DELETE f", params={"ns": ns}
        )


def _setup(repo: Any, graph: MemoryGraphAdapter, namespaces: list[str], pending: str | None = CAP) -> dict[str, Any]:
    suffix = uuid4().hex[:12]
    ns = f"p4a-{suffix}"
    namespaces.append(ns)
    q = graph.create_pending_episode(
        episode_uuid=f"p4a-q-{suffix}", name=f"p4a-{suffix}", content=f"p4a probe {suffix}",
        session_id=f"s-{suffix}", user_id="u", source="unit-test", source_confidence=0.5, namespace=ns,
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
        "finalize_universe_sha256": E, "source_revision_sha256": D, "stage_contract_version": "c1",
        "graphiti_build": "g", "model_identities": ["m"], "model_contract_sha256": D,
        "prompt_bundle_sha256": D, "menhir_build": "1", "candidate_scope": "graphiti-job",
        "output_sha256": E,
    }
    base.update(over)
    return base


def _ready(s: dict[str, Any], *, capture_id: str | None = CAP, epoch: int = 0, started: Any = None, **f: Any) -> str:
    return s["graph"].mark_episode_ready_with_receipt(
        s["q"], worker_id=WORKER, claim_started_at=s["started"] if started is None else started,
        twin_uuid=s["twin"], namespace=s["ns"], gate_epoch=epoch, capture_id=capture_id,
        receipt_fields=_fields(**f), resolved_episode_uuid=s["twin"], nodes_touched=1, edges_touched=2,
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
        fence_lock_cypher("$key", nonce_param="nonce")
        + " SET f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1, f.erasing_ops = ['op-p4a']",
        params={"key": ns, "nonce": "seal"},
    )


def test_erasure_sealed_between_publish_and_ready_is_fenced_and_writes_nothing(
    test_neo4j_repo: Any, graph: MemoryGraphAdapter, namespaces: list[str]
) -> None:
    s = _setup(test_neo4j_repo, graph, namespaces)
    _seal(test_neo4j_repo, s["ns"])
    with pytest.raises(FenceLost):
        _ready(s, epoch=0)
    q, t = _state(test_neo4j_repo, s)
    assert q["state"] == "ENRICHING" and q["resolved"] is None
    assert t == {"outcome": "unavailable", "reason": "pending_finalize", "obs": None, "src": None}


def test_stale_claim_instant_cannot_write_ready_or_the_receipt(
    test_neo4j_repo: Any, graph: MemoryGraphAdapter, namespaces: list[str]
) -> None:
    s = _setup(test_neo4j_repo, graph, namespaces)
    stale = s["started"]
    assert graph.force_release_episode_lease(s["q"], max_attempts=10)
    again = graph.claim_pending_episode(s["q"], max_attempts=10, worker_id=WORKER, lease_seconds=60)
    assert again is not None and str(again["processing_started_at"]) != str(stale)

    assert _ready(s, started=stale) == "not_owner"
    q, t = _state(test_neo4j_repo, s)
    assert q["state"] == "ENRICHING"
    assert t["reason"] == "pending_finalize" and t["src"] is None

    assert _ready(s, started=again["processing_started_at"]) == "ready"
    q, t = _state(test_neo4j_repo, s)
    assert q["state"] == "READY" and t["outcome"] == "complete"


def test_a_different_capture_id_is_unavailable_finalize_interrupted(
    test_neo4j_repo: Any, graph: MemoryGraphAdapter, namespaces: list[str]
) -> None:
    s = _setup(test_neo4j_repo, graph, namespaces)
    assert _ready(s, capture_id="another-claims-capture") == "ready"
    q, t = _state(test_neo4j_repo, s)
    assert q["state"] == "READY"
    assert t["outcome"] == "unavailable" and t["reason"] == "finalize_interrupted"
    assert t["obs"] is None and t["src"] == D  # context written, never a reusable digest


def test_a_matching_capture_id_with_a_complete_capture_is_reusable(
    test_neo4j_repo: Any, graph: MemoryGraphAdapter, namespaces: list[str]
) -> None:
    s = _setup(test_neo4j_repo, graph, namespaces)
    assert _ready(s) == "ready"
    q, t = _state(test_neo4j_repo, s)
    assert q["state"] == "READY" and q["resolved"] == s["twin"]
    assert t == {"outcome": "complete", "reason": None, "obs": D, "src": D}


def test_an_incomplete_capture_is_unavailable_with_its_reason(
    test_neo4j_repo: Any, graph: MemoryGraphAdapter, namespaces: list[str]
) -> None:
    s = _setup(test_neo4j_repo, graph, namespaces)
    assert _ready(s, unavailable_reason="candidates_incomplete", observation_sha256=None) == "ready"
    _q, t = _state(test_neo4j_repo, s)
    assert t["outcome"] == "unavailable" and t["reason"] == "candidates_incomplete" and t["obs"] is None


def test_the_post_lock_check_sees_an_erasure_sealed_while_the_caller_waited_for_the_lock(
    test_neo4j_repo: Any, graph: MemoryGraphAdapter, namespaces: list[str]
) -> None:
    s = _setup(test_neo4j_repo, graph, namespaces)
    # Make sure the fence node exists before the seal transaction holds it.
    assert test_neo4j_repo.execute(
        fence_lock_cypher("$key", nonce_param="nonce") + " RETURN f.erasure_epoch AS e",
        params={"key": s["ns"], "nonce": "init"},
    )
    holding = threading.Event()
    outcome: dict[str, Any] = {}

    def seal_and_hold(tx: Any) -> None:
        tx.execute(
            fence_lock_cypher("$key", nonce_param="nonce")
            + " SET f.erasure_epoch = coalesce(f.erasure_epoch, 0) + 1, f.erasing_ops = ['op-p4a']",
            {"key": s["ns"], "nonce": "seal-hold"},
        )
        holding.set()
        time.sleep(2.0)  # the READY caller blocks on the fence lock meanwhile

    def caller() -> None:
        holding.wait(10)
        try:
            outcome["result"] = _ready(s, epoch=0)
        except FenceLost as exc:
            outcome["fenced"] = exc.reason

    thread = threading.Thread(target=caller)
    thread.start()
    test_neo4j_repo.execute_write(seal_and_hold)
    thread.join(30)
    assert not thread.is_alive()
    assert outcome.get("fenced") in {"epoch_moved", "erasing_ops"}, outcome
    q, t = _state(test_neo4j_repo, s)
    assert q["state"] == "ENRICHING" and t["reason"] == "pending_finalize"
