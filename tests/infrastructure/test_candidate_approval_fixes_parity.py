"""E3c-fix1 statements on BOTH engines (reject token, stale reclaim, abort, stuck list, episode list,
claim allowed-from set, approval TurnEvidence skipped by the scalar lanes, done candidates hidden).

Live tests (``@pytest.mark.online``): they skip without a graph engine. They run on Neo4j and FalkorDB
through the shared ``store`` fixture of the mention service parity module.
"""

# ruff: noqa: F401, F811  (fixtures imported from the sibling parity module)
from __future__ import annotations

import uuid as uuidlib
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from tests.infrastructure.test_candidate_mention_service_parity import (
    _NAMESPACE,
    _seed_candidate,
    _state,
    store,
    tag,
)

pytestmark = pytest.mark.online


def _exists(store: Any, uuid: str) -> bool:
    rows = store.execute("MATCH (c:Entity {uuid:$u}) RETURN count(c) AS c", params={"u": uuid})
    return bool(rows and int(rows[0]["c"]) > 0)


def _props(store: Any, uuid: str) -> dict[str, Any]:
    rows = store.execute(
        "MATCH (c:Entity {uuid:$u}) RETURN c.approval_state AS state, "
        "c.approval_reject_token AS reject_token, c.approval_episode_uuids AS episodes",
        params={"u": uuid},
    )
    return dict(rows[0])


def _reject(adapter: Any, uuid: str, token: str | None) -> bool:
    return bool(adapter.reject_candidate(uuid, namespace=_NAMESPACE, reject_token=token))


def test_reject_deletes_an_episode_owner_only_with_the_matching_token(store: Any, tag: str) -> None:
    adapter = MemoryGraphAdapter(store)
    uuid = _seed_candidate(store, tag, state="failed", episode_uuid="ep-1")
    # pending/failed with an episode: never deletable without a claim.
    assert _reject(adapter, uuid, None) is False
    claim = adapter.begin_candidate_reject(uuid=uuid, namespace=_NAMESPACE, token="tok-a")
    assert claim is not None
    assert _reject(adapter, uuid, None) is False
    assert _reject(adapter, uuid, "tok-wrong") is False
    assert _exists(store, uuid)
    assert _reject(adapter, uuid, "tok-a") is True
    assert not _exists(store, uuid)


def test_stale_rejecting_claim_is_reclaimed_and_the_old_owner_deletes_nothing(
    store: Any, tag: str
) -> None:
    adapter = MemoryGraphAdapter(store)
    uuid = _seed_candidate(store, tag, state="failed", episode_uuid="ep-1")
    assert adapter.begin_candidate_reject(uuid=uuid, namespace=_NAMESPACE, token="old")
    # A fresh claim is not re-claimable.
    assert adapter.begin_candidate_reject(uuid=uuid, namespace=_NAMESPACE, token="new") is None
    store.execute(
        "MATCH (c:Entity {uuid:$u}) SET c.approval_reject_started_at = $t",
        params={"u": uuid, "t": (datetime.now(UTC) - timedelta(hours=1)).isoformat()},
    )
    assert adapter.begin_candidate_reject(uuid=uuid, namespace=_NAMESPACE, token="new")
    assert _reject(adapter, uuid, "old") is False
    assert _exists(store, uuid)
    assert _reject(adapter, uuid, "new") is True


def test_abort_reject_by_token(store: Any, tag: str) -> None:
    adapter = MemoryGraphAdapter(store)
    uuid = _seed_candidate(store, tag, state="failed", episode_uuid="ep-1")
    assert adapter.begin_candidate_reject(uuid=uuid, namespace=_NAMESPACE, token="tok-a")
    assert adapter.abort_candidate_reject(
        uuid=uuid, namespace=_NAMESPACE, code="x", token="tok-wrong"
    ) is False
    assert _props(store, uuid)["state"] == "rejecting"
    assert adapter.abort_candidate_reject(
        uuid=uuid, namespace=_NAMESPACE, code="x", token="tok-a"
    ) is True
    assert _props(store, uuid)["state"] == "failed"


def test_list_stuck_includes_a_stale_rejecting_candidate_only(store: Any, tag: str) -> None:
    adapter = MemoryGraphAdapter(store)
    stale = _seed_candidate(store, tag, state="failed", episode_uuid="ep-1")
    fresh = _seed_candidate(store, tag, state="failed", episode_uuid="ep-2")
    for uuid in (stale, fresh):
        assert adapter.begin_candidate_reject(uuid=uuid, namespace=_NAMESPACE, token="t-" + uuid)
    store.execute(
        "MATCH (c:Entity {uuid:$u}) SET c.approval_reject_started_at = $t",
        params={"u": stale, "t": (datetime.now(UTC) - timedelta(hours=1)).isoformat()},
    )
    cutoff = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    rows = adapter.list_stuck_candidate_approvals(binding_older_than=cutoff, limit=500)
    listed = {r["uuid"]: r["approval_state"] for r in rows}
    assert listed.get(stale) == "rejecting"
    assert fresh not in listed


def test_set_candidate_episode_appends_without_duplicates(store: Any, tag: str) -> None:
    adapter = MemoryGraphAdapter(store)
    uuid = _seed_candidate(store, tag, state="ingesting", token="tok-1", attempts=1)
    for episode in ("ep-1", "ep-2", "ep-1"):
        assert adapter.set_candidate_episode(
            uuid=uuid, namespace=_NAMESPACE, token="tok-1", episode_uuid=episode
        )
    assert list(_props(store, uuid)["episodes"]) == ["ep-1", "ep-2"]


def test_claim_allowed_from_set_gates_the_state(store: Any, tag: str) -> None:
    adapter = MemoryGraphAdapter(store)
    failed = _seed_candidate(store, tag, state="failed")
    kwargs = {"namespace": _NAMESPACE, "token": "tok", "tier": "agent", "started_at": "2023-06-01"}
    # resume_only passes an empty set: a failed candidate is not claimed.
    assert adapter.claim_candidate_ingest(uuid=failed, allowed_from=(), **kwargs) is None
    assert _state(store, failed)["approval_state"] == "failed"
    # An ingesting candidate is not in the default set either.
    ingesting = _seed_candidate(store, tag, state="ingesting", token="tok-1", attempts=1)
    assert adapter.claim_candidate_ingest(uuid=ingesting, **kwargs) is None
    # The default set claims a failed candidate.
    assert adapter.claim_candidate_ingest(uuid=failed, **kwargs) is not None
    assert _state(store, failed)["approval_state"] == "ingesting"


def test_done_candidate_is_hidden_from_review_lists_and_cannot_be_rejected(
    store: Any, tag: str
) -> None:
    adapter = MemoryGraphAdapter(store)
    done = _seed_candidate(store, tag, state="done", token="tok-1", attempts=1)
    pending = _seed_candidate(store, tag, state="pending")
    listed = {c["uuid"] for c in adapter.list_candidates(limit=500, namespace=_NAMESPACE)}
    assert pending in listed and done not in listed
    assert adapter.fetch_candidate(done, namespace=_NAMESPACE) is not None
    assert _reject(adapter, done, None) is False
    assert _exists(store, done)


def _seed_turn(store: Any, tag: str, namespace: str, *, origin: str | None) -> None:
    store.execute(
        """
        CREATE (t:TurnEvidence {turn_id: $tid, turn_key: $tid, namespace: $ns, role: 'user',
                                declarant: 'user', text: 'Apollo Service seats 6',
                                recorded_at: $ts, test_tag: $tag, origin: $origin})
        """,
        params={
            "tid": f"{tag}-{uuidlib.uuid4().hex[:8]}", "ns": namespace, "tag": tag,
            "ts": "2023-05-20T00:00:00+00:00", "origin": origin,
        },
    )


def test_scalar_batch_and_dirty_queries_skip_approval_turn_evidence(store: Any, tag: str) -> None:
    adapter = MemoryGraphAdapter(store)
    approval_ns, normal_ns = f"{tag}-approval", f"{tag}-normal"
    _seed_turn(store, tag, approval_ns, origin="candidate_approval")
    _seed_turn(store, tag, normal_ns, origin=None)
    dirty = set(adapter.list_scalar_dirty_namespaces(perceiver_version="pv-test", limit=5000))
    assert normal_ns in dirty and approval_ns not in dirty
    assert adapter.load_next_scalar_batch(approval_ns, perceiver_version="pv-test") == []
    assert len(adapter.load_next_scalar_batch(normal_ns, perceiver_version="pv-test")) == 1
    counter_dirty = set(adapter.list_dirty_namespaces(limit=5000))
    assert approval_ns not in counter_dirty
