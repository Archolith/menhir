"""Offline contract of the FalkorDB decay delete as one atomic composed command."""

from __future__ import annotations

import logging
from contextlib import contextmanager

import pytest

from menhir.infrastructure.falkor_backend._consolidation_cypher_gates import (
    bridge_and_delete_falkor,
)
from menhir.infrastructure.publish_fence import COPY_NODE_KEY_CYPHER
from menhir.infrastructure.saga_timeout import SAGA_MUTATION_TIMEOUT_S

pytestmark = pytest.mark.unit

_NODE = "decayed-node"
_SIGS = ["RELATES_TO|out|alpha", "RELATES_TO|in|beta"]
_GATE: dict[str, object] = {
    "max_bridge_neighbours": 20,
    "min_days": 90.0,
    "max_edge_count": 3,
    "max_sharpness": 0.1,
    "read_type": "SEMANTIC",
    "read_edge_count": 1,
    "read_sharpness": 0.05,
    "read_recency": "2024-01-01T00:00:00+00:00",
    "requires_target_date": False,
    "read_rel_count": len(_SIGS),
    "read_rel_signatures": list(_SIGS),
}


class _NonReentrantLocks:
    def __init__(self) -> None:
        self.held = False
        self.held_keys: list[list[str]] = []

    @contextmanager
    def hold(self, keys: list[str]):
        if self.held:
            raise AssertionError("the fence lock was taken again inside itself")
        self.held = True
        self.held_keys.append(list(keys))
        try:
            yield
        finally:
            self.held = False


class _StubRepo:
    """Answers each query by its content and records every dispatch."""

    def __init__(
        self,
        *,
        gate_rows: list[dict[str, object]] | None = None,
        neighbors: list[str] | None = None,
        linked: set[frozenset[str]] | None = None,
        composed_row: dict[str, object] | None = None,
        composed_error: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict[str, object], float | None]] = []
        self.fence_locks = _NonReentrantLocks()
        self.gate_rows = (
            gate_rows
            if gate_rows is not None
            else [{"uuid": _NODE, "raw_sigs": list(_SIGS)}]
        )
        self.neighbors = list(neighbors or [])
        self.linked = set(linked or ())
        self.composed_row = composed_row or {"veto": None, "mx_s0": 1}
        self.composed_error = composed_error

    def execute(
        self,
        query: str,
        params: dict[str, object] | None = None,
        *,
        timeout_s: float | None = None,
    ) -> list[dict[str, object]]:
        recorded = dict(params or {})
        self.calls.append((query, recorded, timeout_s))
        if query == COPY_NODE_KEY_CYPHER:
            return [{"fence_key": "default"}]
        if "mx_seed" in query:
            if self.composed_error is not None:
                raise self.composed_error
            return [dict(self.composed_row)]
        if "AS raw_sigs" in query:
            return [dict(row) for row in self.gate_rows]
        if "RETURN DISTINCT uuid" in query:
            return [{"uuid": uuid} for uuid in self.neighbors]
        if "RETURN count(r) AS c" in query:
            pair = frozenset((str(recorded["a"]), str(recorded["b"])))
            return [{"c": 1 if pair in self.linked else 0}]
        raise AssertionError(f"unexpected query: {query}")


def _run(repo: _StubRepo, **overrides: object) -> dict[str, object]:
    return bridge_and_delete_falkor(repo, _NODE, **{**_GATE, **overrides})


def _composed(repo: _StubRepo) -> list[tuple[str, dict[str, object], float | None]]:
    return [call for call in repo.calls if "mx_seed" in call[0]]


def _bridge_pairs_param(params: dict[str, object]) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for value in params.values():
        if not isinstance(value, dict) or "pairs" not in value:
            continue
        pairs = value["pairs"]
        if isinstance(pairs, list) and pairs and isinstance(pairs[0], dict):
            if "edge_uuid" in pairs[0]:
                entries.extend(pairs)
    return entries


def test_bridge_and_delete_is_one_command_with_timeout_and_matching_bridge_uuids() -> None:
    repo = _StubRepo(
        neighbors=["alpha", "beta", "gamma"],
        linked={frozenset({"beta", "gamma"})},
        composed_row={"veto": None, "mx_s0": 2, "mx_s1": 1},
    )

    result = _run(repo)

    composed = _composed(repo)
    assert len(composed) == 1
    query, params, timeout_s = composed[0]
    assert timeout_s == SAGA_MUTATION_TIMEOUT_S
    assert [call for call in repo.calls if call[2] is not None] == composed
    assert "CREATE (a)-[r:RELATES_TO" in query and "DETACH DELETE" in query
    assert "bridged_from: $mx_p0.removed_uuid" in query
    unlinked = _bridge_pairs_param(params)
    assert {(pair["a"], pair["b"]) for pair in unlinked} == {
        ("alpha", "beta"), ("alpha", "gamma")}
    uuids = [str(pair["edge_uuid"]) for pair in unlinked]
    assert all(uuids)
    assert result == {"edges_bridged": 2, "deleted": 1, "bridge_uuids": uuids}
    # Gate read, neighbour read, then one existing-edge read per pair, all under the fence lock,
    # and only then the single composed write command.
    assert repo.calls[0][0] == COPY_NODE_KEY_CYPHER
    assert "AS raw_sigs" in repo.calls[1][0]
    assert "RETURN DISTINCT uuid" in repo.calls[2][0]
    pair_reads = [q for q, _, _ in repo.calls if "RETURN count(r) AS c" in q]
    assert len(pair_reads) == 3
    assert repo.calls[-1] == composed[0]
    assert repo.fence_locks.held_keys == [["default"]]


def test_all_pairs_linked_omits_the_bridge_step_and_still_deletes() -> None:
    repo = _StubRepo(
        neighbors=["alpha", "beta"],
        linked={frozenset({"alpha", "beta"})},
        composed_row={"veto": None, "mx_s0": 1},
    )

    result = _run(repo)

    ((query, params, _timeout),) = _composed(repo)
    assert "DETACH DELETE" in query
    assert "CREATE (a)-[r:RELATES_TO" not in query
    assert _bridge_pairs_param(params) == []
    assert params["mx_p0"] == {"u": _NODE}
    assert result == {"edges_bridged": 0, "deleted": 1, "bridge_uuids": []}


@pytest.mark.parametrize("neighbors", [[], ["alpha"]])
def test_no_pairs_omits_bridge_and_links_guard_and_deletes_as_first_step(
    neighbors: list[str],
) -> None:
    repo = _StubRepo(neighbors=neighbors, composed_row={"veto": None, "mx_s0": 1})

    result = _run(repo)

    ((query, params, _timeout),) = _composed(repo)
    assert "DETACH DELETE" in query
    assert "CREATE (a)-[r:RELATES_TO" not in query
    assert "links_changed" not in query
    assert params["mx_p0"] == {"u": _NODE}
    assert "mx_p1" not in params and "mx_g2" not in params
    assert result == {"edges_bridged": 0, "deleted": 1, "bridge_uuids": []}


def test_a_veto_returns_the_zero_result(caplog: pytest.LogCaptureFixture) -> None:
    repo = _StubRepo(
        neighbors=["alpha", "beta"],
        linked={frozenset({"alpha", "beta"})},
        composed_row={"veto": "links_changed", "mx_s0": 0},
    )

    with caplog.at_level(logging.WARNING):
        result = _run(repo)

    assert result == {"edges_bridged": 0, "deleted": 0}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_guard_cardinality_veto_logs_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    repo = _StubRepo(composed_row={"veto": "guard_cardinality", "mx_s0": 0})

    with caplog.at_level(logging.WARNING):
        result = _run(repo)

    assert result == {"edges_bridged": 0, "deleted": 0}
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "guard_cardinality" in warnings[0].getMessage()


@pytest.mark.parametrize(
    "gate_rows",
    [
        [],
        [{"uuid": _NODE, "raw_sigs": ["RELATES_TO|out|someone-else", _SIGS[1]]}],
        [{"uuid": _NODE, "raw_sigs": _SIGS[:1]}],
    ],
)
def test_a_refused_gate_sends_no_write_command(gate_rows: list[dict[str, object]]) -> None:
    repo = _StubRepo(gate_rows=gate_rows, neighbors=["alpha", "beta"])

    assert _run(repo) == {"edges_bridged": 0, "deleted": 0}
    assert _composed(repo) == []
    assert not [q for q, _, _ in repo.calls if "RETURN count(r) AS c" in q]


def test_cap_exceeded_sends_no_write_command_and_no_pair_read() -> None:
    repo = _StubRepo(neighbors=[f"peer-{i}" for i in range(21)])

    result = _run(repo, max_bridge_neighbours=20)

    assert result == {
        "edges_bridged": 0,
        "deleted": 0,
        "bridge_uuids": [],
        "bridge_skipped_hubs": [_NODE],
        "reason": "bridge_cap_exceeded",
    }
    assert _composed(repo) == []
    assert not [q for q, _, _ in repo.calls if "RETURN count(r) AS c" in q]


def test_a_server_error_from_the_composed_command_propagates() -> None:
    repo = _StubRepo(
        neighbors=["alpha", "beta"],
        linked={frozenset({"alpha", "beta"})},
        composed_error=RuntimeError("server rejected the command"),
    )

    with pytest.raises(RuntimeError, match="server rejected the command"):
        _run(repo)

    composed = _composed(repo)
    assert len(composed) == 1
    writes = [
        q for q, _, _ in repo.calls
        if "DETACH DELETE" in q or "CREATE (a)-[r:RELATES_TO" in q
    ]
    assert len(writes) == 1 and "mx_seed" in writes[0]
    assert [call for call in repo.calls if call[2] is not None] == composed
