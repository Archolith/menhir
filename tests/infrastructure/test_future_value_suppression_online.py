"""A value that starts later replaces nothing yet (#1251), on both engines.

Runs the retire judge's replaced-value read over the real provenance lookup.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.services.retire_judge import _replaced_value_rows

pytestmark = pytest.mark.online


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
    monday_starts = datetime.now(UTC) - timedelta(days=365)
    # The View says what holds now: Friday once it has started, Monday until then.
    started = friday_starts <= datetime.now(UTC)
    view_day, view_starts = ("Friday", friday_starts) if started else ("Monday", monday_starts)
    store.execute(
        f"""
        CREATE (:Entity {{uuid: $ns + '-view', group_id: $ns, view_kind: 'scalar_state',
                         view_subject_uuid: $ns + '-user', view_current: true,
                         ss_attribute: 'day_off', ss_scope: '', ss_kind: 'weekday', ss_unit: '',
                         ss_value: $day, ss_display: $day,
                         valid_at: {"$starts" if native else "datetime($starts)"}}})
        """,
        {"ns": ns, "day": view_day,
         "starts": encode_instant(view_starts) if native else view_starts.isoformat()},
    )
    for day, starts, pending in (
        ("Monday", monday_starts, False),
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


def _texts(ns: str) -> dict[str, str]:
    return {f"{ns}-{day}": f"user has {day}s off" for day in ("Monday", "Friday")}


def _hidden(store: Any, ns: str) -> set[str]:
    """The memories the retire judge nominates as the memory of a replaced value."""
    rows = _replaced_value_rows(build_graph_backend(store), ns, _texts(ns))
    return {str(row["candidate_uuid"]).removeprefix(ns + "-") for row in rows}


def _raw_view_values(store: Any, ns: str) -> set[str]:
    """What the provenance lookup took as the latest stated value of the slot."""
    rows = build_graph_backend(store).suppressible_provenance(
        namespace=ns, candidate_uuids=list(_texts(ns)))
    return {json.loads(row["view_value"]) for row in rows}


@pytest.mark.parametrize("activation_pending", [True, False, None])
async def test_a_value_that_starts_later_hides_nothing(
    store: Any, activation_pending: bool | None
) -> None:
    ns = _seed(
        store, friday_starts=datetime.now(UTC) + timedelta(days=30),
        activation_pending=activation_pending,
    )

    assert _hidden(store, ns) == set()
    # Not only because the View says Monday: the lookup must not take the later Friday as the latest value.
    assert "Friday" not in _raw_view_values(store, ns)


async def test_the_same_value_hides_the_old_memory_once_it_has_started(store: Any) -> None:
    ns = _seed(
        store, friday_starts=datetime.now(UTC) - timedelta(days=1), activation_pending=False
    )

    assert _hidden(store, ns) == {"Monday"}
    assert _raw_view_values(store, ns) == {"Friday"}
