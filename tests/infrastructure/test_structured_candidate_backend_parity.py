"""Structured candidates (E3a) on BOTH graph engines, through the production entry points.

A structured candidate stores a canonical JSON payload immutably, reports an ``approval_state``,
refuses the plain promote path while allowing reject only from pending/failed, and reports a
``structured_conflict`` when a re-add carries a different payload than the node already holds.

This mirrors ``tests/infrastructure/test_entity_profile_backend_parity.py``: the same graph is
built on Neo4j and FalkorDBLite and the exact result each engine produces is asserted. It is a
live test (``@pytest.mark.online``): run it against the stood-up test instances, not in CI's
offline selection. Names and payloads are invented.
"""

from __future__ import annotations

import json
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.structured_candidate import parse_structured_candidate
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

pytestmark = pytest.mark.online


def _structured(mention: str = "my brother", age: int = 40):
    return parse_structured_candidate(
        {
            "mention": mention,
            "kind": "Person",
            "rows": [
                {
                    "attribute": "age",
                    "value_kind": "count",
                    "value": age,
                    "quote": f"he is {age}",
                }
            ],
        }
    )


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "structured-candidate.rdb")
    try:
        yield repo
    finally:
        repo.close()


@pytest.fixture
def adapter(store: Any) -> MemoryGraphAdapter:
    return MemoryGraphAdapter(neo4j=store)


def _tag() -> str:
    return f"sc-{uuidlib.uuid4().hex[:12]}"


def test_create_fetch_round_trip(store: Any, adapter: MemoryGraphAdapter) -> None:
    """Fails if the stored payload or approval_state does not read back identically."""

    tag = _tag()
    payload = _structured()
    created = adapter.create_candidate(
        content="brother age",
        source=f"src-{tag}",
        cluster_id=tag,
        label="brother",
        namespace="default",
        structured=payload,
    )
    assert created["created"] is True
    assert created["structured_conflict"] is False

    fetched = adapter.fetch_candidate(created["uuid"], namespace="default")
    assert fetched is not None
    assert fetched["structured"] == json.loads(payload.to_json())
    assert fetched["approval_state"] == "pending"


def test_plain_candidate_has_no_payload(store: Any, adapter: MemoryGraphAdapter) -> None:
    """Fails if a candidate without a payload reports one, or a pending state."""

    tag = _tag()
    created = adapter.create_candidate(
        content="plain", source=f"src-{tag}", cluster_id=tag, label="plain", namespace="default"
    )
    fetched = adapter.fetch_candidate(created["uuid"], namespace="default")
    assert fetched is not None
    assert fetched["structured"] is None
    assert fetched["approval_state"] is None


def test_on_match_is_immutable(store: Any, adapter: MemoryGraphAdapter) -> None:
    """Fails if a re-add changes the stored payload or the approval_state."""

    tag = _tag()
    first = adapter.create_candidate(
        content="first",
        source=f"src-{tag}",
        cluster_id=tag,
        label="first",
        namespace="default",
        structured=_structured(age=40),
    )
    second = adapter.create_candidate(
        content="second",
        source=f"src-{tag}",
        cluster_id=tag,
        label="second",
        namespace="default",
        structured=_structured(age=41),
    )
    assert second["created"] is False
    assert second["structured_conflict"] is True

    fetched = adapter.fetch_candidate(first["uuid"], namespace="default")
    assert fetched is not None
    # The payload is immutable once created: the first payload is still stored.
    assert fetched["structured"] == json.loads(_structured(age=40).to_json())
    assert fetched["approval_state"] == "pending"


def test_on_match_on_persistent_changes_nothing(store: Any, adapter: MemoryGraphAdapter) -> None:
    """Fails if a re-add refreshes candidate_* on an already-approved PERSISTENT entity."""

    tag = _tag()
    created = adapter.create_candidate(
        content="c", source=f"src-{tag}", cluster_id=tag, label="c", namespace="default"
    )
    assert adapter.promote_candidate(created["uuid"], namespace="default") is True

    # A re-add for the same (source, cluster_id) matches the now-PERSISTENT node.
    adapter.create_candidate(
        content="re-added",
        source=f"src-{tag}",
        cluster_id=tag,
        label="re-added",
        namespace="default",
        notes=["should not land"],
    )

    persisted = adapter.fetch_memory_by_uuid(created["uuid"])
    assert persisted is not None
    assert persisted.get("candidate_evidence_strength") in (None, "")
    assert persisted["scope"] == "PERSISTENT"


def test_promote_refuses_structured(store: Any, adapter: MemoryGraphAdapter) -> None:
    """Fails if the plain promote path flips a structured candidate to PERSISTENT."""

    tag = _tag()
    created = adapter.create_candidate(
        content="c",
        source=f"src-{tag}",
        cluster_id=tag,
        label="c",
        namespace="default",
        structured=_structured(),
    )
    assert adapter.promote_candidate(created["uuid"], namespace="default") is False
    still = adapter.fetch_candidate(created["uuid"], namespace="default")
    assert still is not None
    assert still["structured"] == json.loads(_structured().to_json())


def test_reject_allowed_for_pending(store: Any, adapter: MemoryGraphAdapter) -> None:
    """Fails if a pending structured candidate cannot be rejected."""

    tag = _tag()
    created = adapter.create_candidate(
        content="c",
        source=f"src-{tag}",
        cluster_id=tag,
        label="c",
        namespace="default",
        structured=_structured(),
    )
    assert adapter.reject_candidate(created["uuid"], namespace="default") is True
    assert adapter.fetch_candidate(created["uuid"], namespace="default") is None


def test_reject_refused_for_non_pending_state(store: Any, adapter: MemoryGraphAdapter) -> None:
    """Fails if reject deletes a structured candidate whose approval_state is not pending/failed."""

    tag = _tag()
    created = adapter.create_candidate(
        content="c",
        source=f"src-{tag}",
        cluster_id=tag,
        label="c",
        namespace="default",
        structured=_structured(),
    )
    store.execute(
        "MATCH (n:Entity {uuid: $uuid}) SET n.approval_state = 'committed'",
        params={"uuid": created["uuid"]},
    )
    assert adapter.reject_candidate(created["uuid"], namespace="default") is False
    assert adapter.fetch_candidate(created["uuid"], namespace="default") is not None
