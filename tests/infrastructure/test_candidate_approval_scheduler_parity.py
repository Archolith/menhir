"""Scheduler job ``advance_candidate_approvals`` on BOTH engines (spec ``spec-e3c2.md``).

Counterexample 9: an ``ingesting`` mention candidate whose evidence episode turns READY is advanced to
``done`` by the job with no approve call; a ``pending`` candidate in the same namespace is untouched; a
``binding`` candidate with a fresh ``approval_started_at`` is not listed.

Counterexample 13: once the evidence episode is READY and before any approval, no ``TypedAssertion``
has ``episode_uuid`` equal to that episode or its twin. This asserts only that the enrichment path
wrote no typed values for the approval episode IN THIS HARNESS: real enrichment is not run in the
parity harness (READY is seeded by Cypher), so it does not prove the real worker skips it.

Live test (``@pytest.mark.online``): written without a live database in reach; not yet run.
"""

# ruff: noqa: F401, F811  (fixtures imported from the sibling parity module)
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.services.scheduler_tasks_candidates import advance_candidate_approvals
from tests.infrastructure.test_candidate_mention_service_parity import (
    _count,
    _make_ready,
    _rows_on,
    _seed_candidate,
    _seed_entity,
    _seed_episode,
    _service,
    _state,
    store,
    tag,
)

pytestmark = pytest.mark.online


def _run(service: Any, adapter: Any) -> dict[str, int]:
    return asyncio.run(advance_candidate_approvals(service, adapter))


def test_job_advances_ready_ingesting_candidate_only(store: Any, tag: str, tmp_path: Path) -> None:
    subject = _seed_entity(store, tag)
    episode = _seed_episode(store, tag)
    _make_ready(store, tag, episode, [subject])
    ingesting = _seed_candidate(
        store, tag, state="ingesting", token="tok-1", attempts=1, episode_uuid=episode,
        started_at=datetime.now(UTC).isoformat(),
    )
    pending = _seed_candidate(store, tag, state="pending")
    fresh_binding = _seed_candidate(
        store, tag, state="binding", token="tok-2", attempts=1, episode_uuid=episode,
        subject_uuid=subject, started_at=datetime.now(UTC).isoformat(),
    )
    service = _service(store, tag, tmp_path)

    result = _run(service, MemoryGraphAdapter(store))

    assert _state(store, ingesting)["approval_state"] == "done"
    assert _rows_on(store, subject) >= 1
    assert _state(store, pending)["approval_state"] == "pending"
    assert _state(store, fresh_binding)["approval_state"] == "binding"
    assert result["advanced"] >= 1
    assert result["errors"] == 0


def test_ready_episode_has_no_typed_values_before_approval(
    store: Any, tag: str, tmp_path: Path
) -> None:
    subject = _seed_entity(store, tag)
    episode = _seed_episode(store, tag)
    twin = _make_ready(store, tag, episode, [subject])

    assert _count(
        store,
        "MATCH (a:TypedAssertion) WHERE a.episode_uuid IN [$e, $t] RETURN count(a) AS c",
        e=episode, t=twin,
    ) == 0
