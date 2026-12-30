"""ADR 0028 step 3: the relationship-fact repair writes under the worker's claim fence (offline).

The repair holds fact text in memory, then writes it. An erase between the two blanks the stored
fact, so an unchecked write puts the erased text back. The live counterexamples for both engines are
in tests/test_edge_fact_write_fence_online.py.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from menhir.infrastructure.base.graph_writes import write_edge_facts
from menhir.infrastructure.graphiti_helpers import SYNTHETIC_FACT_PREFIX
from menhir.infrastructure.publish_fence import ClaimFence, FenceLost, GateFence
from menhir.services import enrichment_steps
from menhir.services.enrichment_steps import finalize_from_link, stamp_and_finalize
from tests.test_905_906_878_publish_ready import (
    _adapter,
    _claim,
    _correlation_spy,
    _ctx,
    _extracted,
    _RepairLLM,
    _steps_artifact,
)

pytestmark = pytest.mark.unit

GATE = GateFence(epoch=4)
UPDATE = {"uuid": "e1", "fact": "Alice knows Bob", "fact_source": "original"}
EDGE = SimpleNamespace(uuid="e1", name="KNOWS", fact="Alice knows Bob")
SYNTHETIC_EDGE = SimpleNamespace(uuid="e1", name="a -> b", fact=f"{SYNTHETIC_FACT_PREFIX}a b")


class _Store:
    """A Neo4j-shaped store: one transaction whose claim check returns ``epoch``/``erasing_ops``."""

    def __init__(self, *, epoch: int = 4, erasing_ops: int = 0) -> None:
        self.epoch, self.erasing_ops = epoch, erasing_ops
        self.in_tx: list[str] = []
        self.outside: list[str] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_: Any) -> list[dict]:
        self.outside.append(query)
        return [{"updated": 1}]

    def _tx_execute(self, query: str, params: dict[str, Any]) -> list[dict]:
        self.in_tx.append(query)
        if "AS erasing_ops" in query:
            return [{
                "q_found": True, "node_key": "default", "state": "ENRICHING", "owner": "w-1",
                "instant_ok": True, "no_marker": True, "epoch": self.epoch,
                "erasing_ops": self.erasing_ops, "resolved": None, "reserved": [],
            }]
        return [{"updated": 1}] if "r.fact" in query else []

    def execute_write(self, work: Any) -> Any:
        return work(SimpleNamespace(execute=self._tx_execute))


def test_a_claimed_write_runs_after_the_check_in_the_same_transaction() -> None:
    store = _Store()
    assert write_edge_facts(store, [UPDATE], claim=_claim(), gate=GATE) == 1
    assert store.outside == []
    check = next(i for i, q in enumerate(store.in_tx) if "AS erasing_ops" in q)
    assert "SET r.fact" in store.in_tx[-1] and check < len(store.in_tx) - 1


@pytest.mark.parametrize(
    ("state", "reason"),
    [({"epoch": 5}, "epoch_moved"), ({"erasing_ops": 1}, "erasing_ops")],
    ids=["erase-finished", "erase-running"],
)
def test_an_erase_refuses_the_write(state: dict[str, int], reason: str) -> None:
    store = _Store(**state)
    with pytest.raises(FenceLost) as lost:
        write_edge_facts(store, [UPDATE], claim=_claim(), gate=GATE)
    assert lost.value.reason == reason
    assert not any("SET r.fact" in q for q in store.in_tx + store.outside)


@pytest.mark.parametrize("edge", [EDGE, SYNTHETIC_EDGE], ids=["original", "synthetic"])
def test_both_repair_paths_pass_the_claim_and_the_gate(edge: Any) -> None:
    adapter, claim = _adapter(None), _claim()
    asyncio.run(enrichment_steps._repair_synthetic_edge_facts(
        _ctx(adapter, llm=_RepairLLM(), claim_fence=claim, gate_fence=GATE), [edge], "a b"
    ))
    adapter.update_edge_facts.assert_called_once()
    assert adapter.update_edge_facts.call_args.kwargs == {"claim": claim, "gate": GATE}


def test_a_refused_fact_write_reaches_the_worker_and_is_not_marked_ready() -> None:
    """Other errors of this best-effort step are swallowed; a lost fence must requeue."""
    adapter = _adapter(None)
    adapter.update_edge_facts.side_effect = FenceLost("epoch_moved")
    with patch.object(adapter.backend, "check_publish_fence", lambda *_: None), \
            patch.object(adapter.backend, "run_publish_fenced", lambda c, g, call: call(None)), \
            pytest.raises(FenceLost):
        asyncio.run(stamp_and_finalize(
            _ctx(adapter, {"resolved_episode_uuid": None}, claim_fence=_claim(), gate_fence=GATE),
            _extracted([EDGE]),
        ))
    adapter.mark_episode_ready.assert_not_called()


def test_a_resumed_episode_reads_the_gate_before_the_stored_text() -> None:
    """An erase that completes between the two reads must leave the older epoch in the gate."""
    order: list[str] = []
    epoch = {"now": 4}
    artifact = _steps_artifact()
    adapter = _adapter(artifact)

    def read_artifact(_uuid: str) -> Any:
        order.append("artifact")
        epoch["now"] = 5  # an erase completes right after the text was read
        return artifact

    def read_gate(_key: str) -> GateFence:
        order.append("gate")
        return GateFence(epoch=epoch["now"])

    adapter.linked_twin_artifact.side_effect = read_artifact
    service, _queries = _correlation_spy()
    with patch.object(adapter.backend, "read_gate_fence", read_gate), \
            patch.object(adapter.backend, "check_publish_fence", MagicMock()), \
            patch.object(adapter.backend, "run_publish_fenced", lambda c, g, call: call(None)), \
            patch("menhir.services.correlation_service.CorrelationService", service), \
            patch("menhir.services.enrichment_steps_early.record_mcp_event"), \
            patch("menhir.services.enrichment_steps_stamp.record_mcp_event"):
        assert asyncio.run(
            finalize_from_link(_ctx(adapter, llm=_RepairLLM(), claim_fence=_claim()))
        ) is True

    assert order == ["gate", "artifact"]
    kwargs = adapter.update_edge_facts.call_args.kwargs
    assert isinstance(kwargs["claim"], ClaimFence) and kwargs["gate"].epoch == 4
