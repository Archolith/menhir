"""#219 on both engines: a Graphiti episode stamped at startup is never listed, counted or cleaned up.

The offline file checks the query text; this one runs the queries, so it also catches a wrong
operator or a missing bracket. The graphs start empty and are thrown away.
"""

from __future__ import annotations

import uuid as uuidlib
from typing import Any

import pytest

from menhir.infrastructure.graph_backend import build_graph_backend
from tests.test_erasure_leftover_copies_online import _ago, _Rig, rig  # noqa: F401

pytestmark = [pytest.mark.online]

READY = {"processing_state": "READY", "processing_attempts": 1}


def _queue(rig: _Rig, **props: Any) -> str:  # noqa: F811
    uuid = str(uuidlib.uuid4())
    rig.adapter._episodes.create_pending_episode(
        episode_uuid=uuid, name=f"episode-s-{uuid}", content=props.pop("content", "text"),
        session_id="s", user_id="u", source="user", source_confidence=0.9, namespace=rig.ns,
    )
    rig.repo.execute(
        f"MATCH (n:Episodic {{uuid: $u}}) SET n += $p, n.created_at = {rig.time.format('$at')}",
        params={"u": uuid, "p": props, "at": _ago(24 * 10)},
    )
    return uuid


def _graphiti(rig: _Rig, content: str, **props: Any) -> str:  # noqa: F811
    uuid = str(uuidlib.uuid4())
    at = rig.time.format("$at")
    rig.repo.execute(
        f"CREATE (n:Episodic {{uuid: $u, name: 'g', group_id: $ns, content: $c, created_at: {at},"
        f" valid_at: {at}}}) SET n += $p",
        params={"u": uuid, "ns": rig.ns, "c": content, "at": _ago(24 * 10), "p": props},
    )
    return uuid


def test_stamped_graphiti_episodes_are_left_alone(rig: _Rig) -> None:  # noqa: F811
    pending, failed = _queue(rig), _queue(rig, processing_state="FAILED")
    recovered = _queue(rig, processing_state="READY", processing_attempts=3, enriched_nodes_touched=5)
    zero, empty = _queue(rig, **READY), _queue(rig, content="", **READY)
    graphiti = {_graphiti(rig, "text"), _graphiti(rig, "")}
    # A graph whose Graphiti episodes were requeued before the fix holds these states too.
    graphiti |= {
        _graphiti(rig, "text", processing_state=state, processing_attempts=2)
        for state in ("PENDING", "FAILED", "READY")
    }
    backend = build_graph_backend(rig.repo)
    assert backend.bootstrap_phase_one().success
    stamped = rig.repo.execute(
        "MATCH (n:Episodic) WHERE n.uuid IN $u AND n.processing_state IS NOT NULL "
        "RETURN count(n) AS c", params={"u": sorted(graphiti)},
    )
    assert int(stamped[0]["c"]) == len(graphiti)

    explorer = backend.explorer()
    listed = {
        name: {row["uuid"] for row in getattr(explorer, f"{name}_episodes")(limit=50)}
        for name in ("queued", "failed", "recovered", "successful")
    }
    assert listed == {
        "queued": {pending}, "failed": {failed}, "recovered": {recovered},
        "successful": {zero, empty},
    }
    assert backend.memory_queries().fetch_memory_overview()["ready_count"] == 3

    assert rig.adapter.fetch_orphan_episode_uuids() == [empty]
    assert rig.adapter.cleanup_orphan_episodes() == 1
    assert rig.adapter.reset_zero_extraction_episodes() == 1
    left = {
        row["u"]: row["e"]
        for row in rig.repo.execute(
            "MATCH (n:Episodic) RETURN n.uuid AS u, n.processing_error AS e"
        )
    }
    assert graphiti <= set(left) and empty not in left
    assert {u for u, error in left.items() if error == "zero_extraction_reset"} == {zero}
