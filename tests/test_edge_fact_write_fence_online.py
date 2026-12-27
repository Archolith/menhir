"""ADR 0028 step 3 counterexamples on both engines: an erase between the fact repair's last outside
check and its write must leave the stored fact as the erase left it."""

from __future__ import annotations

import asyncio
import uuid as uuidlib
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.publish_fence import (
    ClaimFence,
    FenceLost,
    GateFence,
    check_fence,
    read_gate_fence,
)
from menhir.services import enrichment_steps

pytestmark = pytest.mark.online

OLD = "Alice leads the hidden project"
STARTED = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "edge-fact-fence.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def case(store: Any) -> Iterator[SimpleNamespace]:
    from menhir.infrastructure.cypher_dialect import dialect_for
    from menhir.infrastructure.falkor import encode_instant

    tag = f"ef-{uuidlib.uuid4().hex[:8]}"
    ns = f"{tag}-ns"
    started = encode_instant(STARTED) if dialect_for(store).native else STARTED
    store.execute(
        """
        CREATE (:EvidenceNamespaceFence {namespace_key: $ns, generation: 0, erasure_epoch: 0,
                                         erasing_ops: []})
        CREATE (:Episodic {uuid: $q, group_id: $ns, namespace: $ns, processing_state: 'ENRICHING',
                           processing_owner: 'w-1', processing_started_at: $started,
                           reserved_twin_uuids: [$twin], publish_protocol: 2})
        CREATE (:Entity {uuid: $a, group_id: $ns, namespace: $ns})
               -[:RELATES_TO {uuid: $edge, group_id: $ns, fact: $old, episodes: [$twin]}]->
               (:Entity {uuid: $b, group_id: $ns, namespace: $ns})
        """,
        params={"ns": ns, "q": f"{tag}-q", "twin": f"{tag}-twin", "started": started,
                "a": f"{tag}-a", "b": f"{tag}-b", "edge": f"{tag}-edge", "old": OLD},
    )
    claim = ClaimFence(
        q_uuid=f"{tag}-q", worker_id="w-1", claim_started_at=STARTED, namespace_key=ns,
        reserved_twin_uuid=f"{tag}-twin",
    )
    try:
        yield SimpleNamespace(store=store, ns=ns, edge=f"{tag}-edge", claim=claim)
    finally:
        store.execute(
            "MATCH (n) WHERE n.uuid STARTS WITH $tag OR n.namespace_key = $ns DETACH DELETE n",
            params={"tag": tag, "ns": ns},
        )


def _fact(case: SimpleNamespace) -> tuple[Any, Any]:
    row = case.store.execute(
        "MATCH ()-[r:RELATES_TO {uuid: $u}]->() RETURN r.fact AS fact, r.fact_source AS source",
        params={"u": case.edge},
    )[0]
    return row["fact"], row["source"]


def _repair(case: SimpleNamespace, gate: GateFence) -> None:
    """The production repair step with the fact text the worker holds in memory."""
    ctx = SimpleNamespace(
        graph_adapter=MemoryGraphAdapter(neo4j=case.store), claim_fence=case.claim,
        gate_fence=gate, episode_uuid=case.claim.q_uuid, claimed={"namespace": case.ns}, llm=None,
    )
    asyncio.run(enrichment_steps._repair_synthetic_edge_facts(
        ctx, [SimpleNamespace(uuid=case.edge, name="LEADS", fact=OLD)], "text"
    ))


def _scrub(case: SimpleNamespace, *, finished: bool, flagged: bool) -> None:
    """What an erase leaves on a shared fact: blank text, a moved epoch, and the rebuild flag until
    the re-derive job has run. ``finished`` is False while the erase still lists its operation."""
    case.store.execute(
        """
        MATCH (f:EvidenceNamespaceFence {namespace_key: $ns}), ()-[r:RELATES_TO {uuid: $u}]->()
        SET f.erasure_epoch = 1, f.erasing_ops = $ops, r.fact = '', r.rederive_pending = $flagged
        """,
        params={"ns": case.ns, "u": case.edge, "ops": [] if finished else ["op-1"],
                "flagged": flagged},
    )


def test_the_fact_is_written_while_the_claim_holds(case: SimpleNamespace) -> None:
    _repair(case, read_gate_fence(case.store, case.ns))
    assert _fact(case) == (OLD, "original")


@pytest.mark.parametrize(
    ("finished", "flagged"),
    [(False, True), (True, True), (True, False)],
    ids=["erase-running", "erase-finished", "text-rebuilt"],
)
def test_an_erase_after_the_last_outside_check_is_not_undone(
    case: SimpleNamespace, finished: bool, flagged: bool
) -> None:
    gate = read_gate_fence(case.store, case.ns)
    check_fence(case.store, case.claim, gate)
    _scrub(case, finished=finished, flagged=flagged)
    with pytest.raises(FenceLost):
        _repair(case, gate)
    assert _fact(case) == ("", None)


def test_a_fact_waiting_for_its_rebuild_is_skipped(case: SimpleNamespace) -> None:
    """The epoch was read after the erase, so only the flag protects the fact."""
    _scrub(case, finished=True, flagged=True)
    _repair(case, read_gate_fence(case.store, case.ns))
    assert _fact(case) == ("", None)
