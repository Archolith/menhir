"""P4 write attribution: who published a project, recorded in the publication CAS statement.

Offline lane: the statement text and parameters, the apply path's explicit attribution, and the
request-auth classification. The online lane (real engines) is
`tests/infrastructure/test_p4_write_attribution_online.py`.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.core.request_context import (
    bind_request_auth_mode,
    request_write_auth,
    reset_request_auth_mode,
)
from menhir.infrastructure.project_identity_binding import root_key_for
from menhir.infrastructure.structure_write_fence import (
    WRITE_AUTH_SELF_DECLARED,
    WRITE_AUTH_SYSTEM,
    WRITE_AUTH_VERIFIED,
    IdentityClaim,
    StaleObservation,
    WriteAttribution,
    lock_structure_project,
    record_cypher_for,
)
from menhir.services.observation_apply import apply_observation
from tests.test_observation_apply import _adapter, _observation

pytestmark = pytest.mark.unit


class _Tx:
    def __init__(self, rows: list[dict[str, Any]], stored_last: int | None = None) -> None:
        self._rows = rows
        self._stored_last = stored_last
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        if "RETURN DISTINCT rival.project_id" in query:
            return []
        if "p.last_observation_at AS last" in query:
            return [{"last": self._stored_last}]
        return list(self._rows)


def _claim() -> IdentityClaim:
    return IdentityClaim(
        project_id="p4-project",
        root_key=root_key_for("/srv/menhir"),
        generation=1,
        host="remote:laptop",
    )


def test_the_attribution_set_is_in_the_publication_cas_statement() -> None:
    attribution = WriteAttribution(by="alice", source="observation:up-1", auth=WRITE_AUTH_VERIFIED)
    tx = _Tx([{"project_id": "p4-project"}])

    lock_structure_project(
        tx, _claim(), scan_generation=2, structure_name="menhir", observation_at=200,
        attribution=attribution,
    )

    # Name lock, then the guard; attribution adds no statement of its own.
    assert len(tx.calls) == 2, "attribution must not cost an extra statement"
    assert "StructureNameLock" in tx.calls[0][0]
    query, params = tx.calls[1]
    assert params["write_by"] == "alice"
    assert params["write_source"] == "observation:up-1"
    assert params["write_auth"] == "verified"
    for needle in ("p.last_write_by = $write_by", "p.last_write_source = $write_source",
                   "p.last_write_auth = $write_auth", "p.last_write_at = timestamp()"):
        assert needle in query, needle
    # After every gate (the SET only runs for a row that passed the guard, order and ownership).
    assert query.index("$observation_at > p.last_observation_at") < query.index("p.last_write_by")
    assert query.index("rival_owners") < query.index("p.last_write_by")
    # FalkorDB shape: WITH p before the SET and after it.
    squeezed = " ".join(query.split())
    assert "WITH p SET p.last_observation_at" in squeezed
    assert "p.last_write_at = timestamp() WITH p" in squeezed


def test_without_attribution_the_statement_records_no_writer() -> None:
    assert "last_write" not in record_cypher_for(None)
    tx = _Tx([{"project_id": "p4-project"}])
    lock_structure_project(tx, _claim(), scan_generation=2, observation_at=None)
    query, params = tx.calls[0]
    assert "last_write" not in query
    assert "write_by" not in params


def test_a_refused_publication_attributes_nothing() -> None:
    """The SET rides the same statement, so a refusal matches no row and the SET never runs."""
    attribution = WriteAttribution(by="mallory", source="observation:up-2", auth=WRITE_AUTH_SELF_DECLARED)
    tx = _Tx([], stored_last=200)

    with pytest.raises(StaleObservation):
        lock_structure_project(
            tx, _claim(), scan_generation=2, observation_at=100, attribution=attribution
        )

    # Exactly the guarded statement and the read-only diagnosis; no separate write statement.
    assert len(tx.calls) == 2
    assert "last_write_by" not in tx.calls[1][0]


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("client_token", WRITE_AUTH_VERIFIED),
        ("oauth", WRITE_AUTH_VERIFIED),
        ("header", WRITE_AUTH_SELF_DECLARED),
        ("query", WRITE_AUTH_SELF_DECLARED),
        ("admin", WRITE_AUTH_SELF_DECLARED),
        ("none", WRITE_AUTH_SELF_DECLARED),
    ],
)
def test_request_write_auth_classifies_the_auth_mode(mode: str, expected: str) -> None:
    token = bind_request_auth_mode(mode)
    try:
        assert request_write_auth() == expected
    finally:
        reset_request_auth_mode(token)


def test_a_remote_apply_attributes_to_the_upload() -> None:
    adapter, backend = _adapter(hosted=True, bound=None)

    result = apply_observation(
        adapter, _observation(), host_label="laptop", root_path="/srv/proj", name="proj",
        scan_started_at=1234567890, principal="alice", upload_id="up-1",
        write_auth=WRITE_AUTH_VERIFIED,
    )

    assert result["applied"] is True
    attribution = backend.write_calls[0]["attribution"]
    assert attribution == WriteAttribution(by="alice", source="observation:up-1", auth="verified")
    assert attribution.params() == {
        "write_by": "alice", "write_source": "observation:up-1", "write_auth": "verified",
    }


def test_a_remote_apply_defaults_to_self_declared() -> None:
    adapter, backend = _adapter(hosted=True, bound=None)

    apply_observation(
        adapter, _observation(), host_label="laptop", root_path="/srv/proj", name="proj",
        scan_started_at=1234567890, principal="alice", upload_id="up-1",
    )

    assert backend.write_calls[0]["attribution"].auth == WRITE_AUTH_SELF_DECLARED


def test_projects_listing_carries_last_write_or_none() -> None:
    from menhir.infrastructure.graph_backend import build_graph_backend

    rows = [
        {"name": "attributed", "description": "", "lw_by": "alice", "lw_source": "observation:up-1",
         "lw_auth": "verified", "lw_at": 1700},
        {"name": "legacy", "description": "", "lw_by": None, "lw_source": None,
         "lw_auth": None, "lw_at": None},
    ]

    class _Store:
        def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            assert "last_write_by" in query
            return rows

    listed = {r["name"]: r for r in build_graph_backend(_Store()).list_structure_projects()}

    assert listed["attributed"]["last_write"] == {
        "by": "alice", "source": "observation:up-1", "auth": "verified", "at": 1700,
    }
    assert listed["legacy"]["last_write"] is None


def test_system_attribution_label_is_stable() -> None:
    assert WRITE_AUTH_SYSTEM == "system"
