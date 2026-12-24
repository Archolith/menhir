"""A value that starts later must not hide the memory that is true now (#1251), on both engines.

Runs recall's own suppression step for a "now" question over the real provenance read.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.services.recall_support_frontier import RecallFrontierMixin

pytestmark = pytest.mark.online

QUESTION = "What is my day off now?"


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    with FalkorLiteRepository(tmp_path / "future-value.rdb") as repo:
        yield repo


def _seed(store: Any, *, friday_starts: datetime, activation_pending: bool | None) -> str:
    """Monday has been the day off for a year; Friday takes over at ``friday_starts``."""
    ns = "ns1251-" + uuid4().hex
    native = build_graph_backend(store).dialect.native
    store.execute(
        """
        CREATE (:Entity {uuid: $ns + '-view', group_id: $ns, view_kind: 'scalar_state',
                         view_subject_uuid: $ns + '-user', view_current: true,
                         ss_attribute: 'day_off', ss_scope: '', ss_kind: 'weekday', ss_unit: ''})
        """,
        {"ns": ns},
    )
    for day, starts, pending in (
        ("Monday", datetime.now(UTC) - timedelta(days=365), False),
        ("Friday", friday_starts, activation_pending),
    ):
        store.execute(
            f"""
            CREATE (ep:Episodic {{uuid: $id + '-episode', group_id: $ns}})
                   -[:MENTIONS]->(:Entity {{uuid: $id, group_id: $ns, name: $text}})
            CREATE (:TypedAssertion {{assertion_id: $id + '-assertion', namespace: $ns,
                episode_uuid: $id + '-episode', subject_uuid: $ns + '-user', subject_display: 'user',
                attribute: 'day_off', scope: '', value_kind: 'weekday', unit: '',
                operation: 'absolute', value_json: $value, stated_span: $span, evidence_tier: 'user',
                valid_at: {"$starts" if native else "datetime($starts)"},
                binding_pending: false, superseded: false, activation_pending: $pending}})
            """,
            {
                "ns": ns, "id": f"{ns}-{day}", "text": f"user has {day}s off",
                "value": json.dumps(day), "span": f"my day off is {day}", "pending": pending,
                "starts": encode_instant(starts) if native else starts.isoformat(),
            },
        )
    return ns


async def _hidden(store: Any, ns: str) -> set[str]:
    service = SimpleNamespace(graph_adapter=SimpleNamespace(backend=build_graph_backend(store)))
    memories = [{"uuid": f"{ns}-{day}", "name": f"user has {day}s off"} for day in ("Monday", "Friday")]
    hidden = await RecallFrontierMixin._plan_view_authority_suppression(service, QUESTION, ns, memories)
    return {uuid.removeprefix(ns + "-") for uuid in hidden}


@pytest.mark.parametrize("activation_pending", [True, False, None])
async def test_a_value_that_starts_later_hides_nothing(
    store: Any, activation_pending: bool | None
) -> None:
    ns = _seed(
        store, friday_starts=datetime.now(UTC) + timedelta(days=30),
        activation_pending=activation_pending,
    )

    assert await _hidden(store, ns) == set()


async def test_the_same_value_hides_the_old_memory_once_it_has_started(store: Any) -> None:
    ns = _seed(
        store, friday_starts=datetime.now(UTC) - timedelta(days=1), activation_pending=False
    )

    assert await _hidden(store, ns) == {"Monday"}
