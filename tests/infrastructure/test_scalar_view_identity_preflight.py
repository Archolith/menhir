"""B7 preflight reports scalar-state identity cardinality, never a winner."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.infrastructure.view_query_repository import _ScalarViewIdentityPreflight as Outcome
from menhir.infrastructure.view_repository import ViewRepository


class _ReadRecorder:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append((query, params))
        return self.rows


@pytest.mark.parametrize(
    ("scope", "physical"),
    [("default", ["default", ""]), ("Fixture-Team", ["Fixture-Team"])],
)
def test_preflight_binds_only_exact_keys_and_trusted_scope(scope: str, physical: list[str]) -> None:
    recorder = _ReadRecorder([{"current_count": 1, "verified_count": 1}])
    keys = ("default::fixture-widget::size", "::fixture-widget::size") if scope == "default" else (
        "Fixture-Team::fixture-widget::size",
    )
    actual = ViewRepository(recorder)._preflight_scalar_view_identity(
        trusted_namespace=scope, candidate_view_keys=keys,
    )
    assert actual is Outcome.ONE_CURRENT
    [(query, params)] = recorder.calls
    assert params == {"candidate_view_keys": list(keys), "tenant_namespaces": physical}
    assert "MATCH (n:Entity {view_kind: 'scalar_state'})" in query
    assert "WHERE n.view_key IN $candidate_view_keys AND coalesce(n.view_current, true)" in query
    assert "RETURN count(n) AS current_count, count(CASE WHEN" in query
    assert "n.group_id IN $tenant_namespaces" in query
    assert "(n.namespace IS NULL OR n.namespace IN $tenant_namespaces)" in query
    assert "(n.view_class IS NULL OR n.view_class = 'FACT')" in query
    assert "n.structure_role IS NULL" in query
    assert "NOT coalesce(n.is_evidence_projection, false)" in query
    assert "THEN 1 END) AS verified_count" in query
    assert not {"CREATE", "MERGE", "SET", "DELETE", "REMOVE", "CALL", "LIMIT"}.intersection(query.split())


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([{"current_count": 0, "verified_count": 0}], Outcome.NO_CURRENT),
        ([{"current_count": 1, "verified_count": 1}], Outcome.ONE_CURRENT),
        ([{"current_count": 2, "verified_count": 2}], Outcome.MULTIPLE_CURRENT),
        ([{"current_count": 3, "verified_count": 2}], Outcome.UNVERIFIED),
        ([{"current_count": 1, "verified_count": 0}], Outcome.UNVERIFIED),
        ([{"current_count": 0, "verified_count": 1}], Outcome.UNVERIFIED),
        ([{"current_count": -1, "verified_count": -1}], Outcome.UNVERIFIED),
        ([{"current_count": False, "verified_count": False}], Outcome.UNVERIFIED),
        ([{"current_count": 0}], Outcome.UNVERIFIED),
        ([], Outcome.UNVERIFIED),
        ([{}, {}], Outcome.UNVERIFIED),
        ([None], Outcome.UNVERIFIED),
    ],
)
def test_preflight_never_reinterprets_bad_or_partial_counts(
    rows: list[Any], expected: Outcome,
) -> None:
    recorder = _ReadRecorder(rows)
    assert ViewRepository(recorder)._preflight_scalar_view_identity(
        trusted_namespace="default", candidate_view_keys=("default::widget::size",),
    ) is expected


@pytest.mark.parametrize("scope", [None, "", "  ", " default", "Fixture Team", 0])
def test_preflight_requires_resolved_logical_scope(scope: Any) -> None:
    recorder = _ReadRecorder([])
    with pytest.raises(ValueError, match="explicit logical namespace"):
        ViewRepository(recorder)._preflight_scalar_view_identity(
            trusted_namespace=scope, candidate_view_keys=("default::widget::size",),
        )
    assert recorder.calls == []


@pytest.mark.parametrize("keys", [(), ("",), (" edge::case::1",), ("a", "a"), ("a", "b", "c"), "a"])
def test_preflight_refuses_malformed_candidate_batches(keys: Any) -> None:
    recorder = _ReadRecorder([])
    with pytest.raises(ValueError, match="exact candidate keys"):
        ViewRepository(recorder)._preflight_scalar_view_identity(
            trusted_namespace="default", candidate_view_keys=keys,
        )
    assert recorder.calls == []


@pytest.fixture(params=["neo4j", "falkor"])
def disposable_view_store(
    request: pytest.FixtureRequest, tmp_path: Path,
) -> Iterator[tuple[Any, str]]:
    token = uuid4().hex
    with ExitStack() as stack:
        if request.param == "neo4j":
            # Reuse the guarded test driver without the general fixture's whole-graph teardown.
            store = request.getfixturevalue("_session_neo4j_repo")
        else:
            pytest.importorskip("redislite.falkordb_client")
            from menhir.infrastructure.falkor import FalkorLiteRepository

            store = stack.enter_context(FalkorLiteRepository(tmp_path / "view-identity.rdb"))
        try:
            yield store, token
        finally:
            # Some malformed fixtures intentionally have no UUID, so clean by a test-owned tag.
            store.execute("MATCH (n {b7_fixture_token: $token}) DELETE n", {"token": token})


@pytest.mark.online
def test_preflight_reads_only_candidate_scalar_state_facts(disposable_view_store: tuple[Any, str]) -> None:
    store, token = disposable_view_store
    repo = ViewRepository(store)
    # Same slot, two historical keys. These literal fixtures never call a View
    # application writer or derive a new identity on the basis of the result.
    old_key = f"default::{token}::material"
    new_key = f"::{token}::material"
    named_key = f"Fixture-Team::{token}::color"

    def seed(key: str, namespace: str | None, group: str | None, **extra: Any) -> None:
        label = "Metric" if extra.pop("metric", False) else "Entity"
        props = {
            "uuid": uuid4().hex,
            "b7_fixture_token": token,
            "view_kind": "scalar_state",
            "view_key": key,
            **({"namespace": namespace} if namespace is not None else {}),
            **({"group_id": group} if group is not None else {}),
            **extra,
        }
        store.execute(f"CREATE (n:{label}) SET n += $props", {"props": props})

    def read(scope: str, *keys: str) -> Outcome:
        return repo._preflight_scalar_view_identity(trusted_namespace=scope, candidate_view_keys=keys)

    seed(old_key, "default", "default", view_current=False)
    seed(old_key, "default", "default", view_kind="scalar_history")
    seed(old_key, "default", "default", metric=True)
    seed(f"default::{token}::size", "default", "default")
    assert read("default", old_key, new_key) is Outcome.NO_CURRENT

    seed(old_key, "default", "default", view_class="FACT", ss_view_key_current=old_key)
    assert read("default", old_key, new_key) is Outcome.ONE_CURRENT
    seed(new_key, "default", "", view_current=True, ss_view_key_current=new_key)
    assert read("default", new_key) is Outcome.ONE_CURRENT
    assert read("default", old_key, new_key) is Outcome.MULTIPLE_CURRENT
    assert read("default", new_key, old_key) is Outcome.MULTIPLE_CURRENT

    seed(named_key, None, "Fixture-Team", view_current=True)
    assert read("Fixture-Team", named_key) is Outcome.ONE_CURRENT
    assert read("fixture-team", named_key) is Outcome.UNVERIFIED

    unresolved = f"default::{token}::finish"
    seed(unresolved, None, None, view_current=True)
    assert read("default", unresolved) is Outcome.UNVERIFIED

    mismatched = f"default::{token}::seats"
    seed(mismatched, "Fixture-Team", "", view_current=True)
    assert read("default", mismatched) is Outcome.UNVERIFIED

    namespace_only = f"default::{token}::volume"
    seed(namespace_only, "default", None, view_current=True)
    assert read("default", namespace_only) is Outcome.UNVERIFIED

    missing_id = f"default::{token}::height"
    seed(missing_id, "default", "default", view_current=True, uuid=None)
    assert read("default", missing_id) is Outcome.UNVERIFIED

    stale_current_ref = f"default::{token}::width"
    seed(stale_current_ref, "default", "default", view_current=True, ss_view_key_current=new_key + "-old")
    assert read("default", stale_current_ref) is Outcome.UNVERIFIED

    conflicting_class = f"default::{token}::shape"
    seed(conflicting_class, "default", "default", view_class="METRIC")
    assert read("default", conflicting_class) is Outcome.UNVERIFIED

    marked_structure = f"default::{token}::length"
    seed(marked_structure, "default", "", structure_role="file")
    assert read("default", marked_structure) is Outcome.UNVERIFIED
