"""Offline parity checks for artifact reconciliation readiness/backfill (#1256).

FalkorDBLite must *inspect* installed UNIQUE constraints before reporting
readiness (plain indexes enforce nothing), backfill the same legacy
version/integrity/schema legs as Neo4j with the same deterministic locator
keys, and return the service's ``applied`` contract from mark-unresolved.
"""

from __future__ import annotations

from typing import Any

import pytest

from menhir.infrastructure.falkor_backend.todos_and_artifacts import (
    FalkorWorkArtifactRepository,
)
from menhir.infrastructure.schema import ARTIFACT_RECONCILIATION_REQUIRED_CONSTRAINTS
from menhir.infrastructure.work_artifact_repository import WorkArtifactRepository

pytestmark = pytest.mark.unit

_TUPLES = {
    "work_artifact_uuid_unique": ("WorkArtifact", ("artifact_uuid",)),
    "artifact_source_uuid_unique": ("ArtifactSource", ("source_uuid",)),
    "artifact_source_locator_unique": ("ArtifactSource", ("current_locator_key",)),
    "artifact_reconcile_cursor_repository_unique": (
        "ArtifactReconciliationCursor",
        ("repository",),
    ),
}


def _constraint_rows(names: list[str]) -> list[dict[str, Any]]:
    return [
        {
            "type": "UNIQUE",
            "entitytype": "NODE",
            "label": _TUPLES[name][0],
            "properties": list(_TUPLES[name][1]),
            "status": "OPERATIONAL",
        }
        for name in names
    ]


class _StubFalkor:
    """Records calls; ``CALL db.constraints()`` answers from a queue, last repeats."""

    database = "testdb"

    def __init__(self, constraint_responses: list[list[dict[str, Any]]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._constraint_responses = list(constraint_responses or [[]])

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        if "db.constraints()" in query:
            if len(self._constraint_responses) > 1:
                return self._constraint_responses.pop(0)
            return self._constraint_responses[0]
        return []


class _StubNeo4j:
    def __init__(self, responses: list[list[dict[str, Any]]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._responses = list(responses or [[]])

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]


def _falkor(stub: _StubFalkor) -> FalkorWorkArtifactRepository:
    return FalkorWorkArtifactRepository(stub)


def test_activate_reports_not_ready_when_constraints_absent() -> None:
    stub = _StubFalkor([[]])
    result = _falkor(stub).activate_artifact_reconciliation_schema()

    assert result["ready"] is False
    assert result["constraints_online"] == []
    assert result["constraints_missing"] == sorted(ARTIFACT_RECONCILIATION_REQUIRED_CONSTRAINTS)


def test_activate_reports_ready_only_when_all_tuples_operational() -> None:
    stub = _StubFalkor([_constraint_rows(list(_TUPLES))])
    result = _falkor(stub).activate_artifact_reconciliation_schema()

    assert result["ready"] is True
    assert result["constraints_missing"] == []
    assert result["constraints_online"] == sorted(ARTIFACT_RECONCILIATION_REQUIRED_CONSTRAINTS)


def test_activate_installs_missing_constraints_then_reverifies() -> None:
    all_names = list(_TUPLES)
    partial = _constraint_rows(all_names[:3])
    stub = _StubFalkor([partial, _constraint_rows(all_names)])
    installed: list[tuple[Any, ...]] = []

    class _Client:
        def execute_command(self, *args: Any) -> None:
            installed.append(args)

    class _Db:
        client = _Client()

    stub._get_db = lambda: _Db()  # type: ignore[attr-defined]

    result = _falkor(stub).activate_artifact_reconciliation_schema()

    assert result["ready"] is True
    assert len(installed) == 1
    command = installed[0]
    assert command[:3] == ("GRAPH.CONSTRAINT", "CREATE", "testdb")
    assert "ArtifactReconciliationCursor" in command


class _BackfillFalkor(_StubFalkor):
    def __init__(self, select_rows: list[dict[str, Any]]) -> None:
        super().__init__()
        self._select_rows = [select_rows, []]

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        if "UNWIND $updates" in query:
            return []
        return self._select_rows.pop(0)


def test_backfill_stamps_legacy_legs_with_domain_locator_key() -> None:
    stub = _BackfillFalkor(
        [
            {
                "node_id": "7",
                "repository": " menhir ",
                "medium": "markdown",
                "path": " a.md ",
                "version": "f441a237" * 5,
                "version_kind": None,
                "resolution_status": None,
            },
            {
                "node_id": "8",
                "repository": "menhir",
                "medium": "markdown",
                "path": "old.md",
                "version": None,
                "version_kind": None,
                "resolution_status": "unresolved",
            },
        ]
    )

    assert _falkor(stub).backfill_current_locator_keys() == 2

    select_query, select_params = stub.calls[0]
    assert "coalesce(s.schema_version, 1) < $schema_version" in select_query
    assert "s.version IS NOT NULL AND s.version_kind IS NULL" in select_query
    assert select_params["schema_version"] == 2

    _set_query, set_params = stub.calls[1]
    updates = set_params["updates"]
    assert updates[0]["key"] == "menhir|markdown|a.md"
    assert updates[0]["version_kind"] == "legacy_commit_sha"
    assert updates[1]["key"] is None
    assert set_params["schema_version"] == 2
    assert set_params["integrity_algorithm"] == "sha256"


def test_backfill_source_uuids_mints_dashed_uuids() -> None:
    stub = _StubFalkor()
    batches: list[list[dict[str, Any]]] = [[{"node_id": "3"}], []]
    original_execute = stub.execute

    def execute(query: str, params: dict[str, Any] | None = None, **kw: Any) -> list[dict[str, Any]]:
        stub.calls.append((query, dict(params or {})))
        if "UNWIND $updates" in query:
            return []
        return batches.pop(0)

    stub.execute = execute  # type: ignore[method-assign]
    try:
        assert _falkor(stub).backfill_source_uuids() == 1
    finally:
        stub.execute = original_execute  # type: ignore[method-assign]

    updates = stub.calls[1][1]["updates"]
    assert updates[0]["uid"].count("-") == 4


def test_mark_unresolved_returns_applied_contract_and_v2_schema() -> None:
    stub = _StubFalkor()
    repo = _falkor(stub)
    kwargs = {
        "source_uuid": "s1",
        "reason": "missing on disk",
        "expected_artifact_uuid": "a1",
        "expected_locator": {"repository": "menhir", "medium": "markdown", "path": "a.md"},
        "expected_integrity": None,
        "expected_last_reconciled_at": None,
    }

    responses = iter([[], [{"artifact_uuid": "a1", "fresh": False}], [{"artifact_uuid": "a1", "fresh": True}]])
    stub.execute = lambda query, params=None, **kw: next(responses)  # type: ignore[method-assign]
    try:
        assert repo.mark_artifact_source_unresolved(**kwargs) == {
            "applied": False,
            "reason": "source_not_found",
        }
        assert repo.mark_artifact_source_unresolved(**kwargs) == {
            "applied": False,
            "reason": "stale_source_snapshot",
        }
        assert repo.mark_artifact_source_unresolved(**kwargs) == {
            "applied": True,
            "artifact_uuid": "a1",
        }
    finally:
        del stub.execute  # type: ignore[attr-defined]


def test_mark_unresolved_stamps_source_schema_version_two() -> None:
    stub = _StubFalkor()
    seen: list[dict[str, Any]] = []

    def execute(query: str, params: dict[str, Any] | None = None, **_kw: Any) -> list[dict[str, Any]]:
        seen.append(dict(params or {}))
        return [{"artifact_uuid": "a1", "fresh": True}]

    stub.execute = execute  # type: ignore[method-assign]
    _falkor(stub).mark_artifact_source_unresolved(
        source_uuid="s1",
        reason="missing",
        expected_artifact_uuid="a1",
        expected_locator={"repository": "menhir", "medium": "markdown", "path": "a.md"},
        expected_integrity=None,
        expected_last_reconciled_at=None,
    )
    assert seen[0]["schema_version"] == 2
    assert seen[0]["lock_token"].count("-") == 4


def test_preflight_keys_match_on_both_engines() -> None:
    row = {
        "sources": 3,
        "missing_source_uuids": 1,
        "missing_locator_keys": 1,
        "duplicate_artifact_uuids": 0,
        "duplicate_source_uuids": 0,
        "duplicate_raw_locators": 0,
        "duplicate_locator_keys": 0,
        "duplicate_cursor_repositories": 0,
        "stale_schema_versions": 2,
        "missing_version_kinds": 1,
        "missing_integrity_algorithms": 1,
    }
    neo_stub = _StubNeo4j([[row]])
    falkor_stub = _StubFalkor()
    falkor_stub.execute = lambda query, params=None, **kw: [row]  # type: ignore[method-assign]
    try:
        neo_result = WorkArtifactRepository(neo_stub).artifact_reconciliation_preflight()
        falkor_result = _falkor(falkor_stub).artifact_reconciliation_preflight()
    finally:
        del falkor_stub.execute  # type: ignore[attr-defined]

    assert neo_result == row
    assert falkor_result == row
    assert "stale_schema_versions" in neo_stub.calls[0][0]
    assert neo_stub.calls[0][1]["schema_version"] == 2
