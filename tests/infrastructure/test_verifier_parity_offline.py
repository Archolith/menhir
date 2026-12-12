"""Offline parity checks for verifier bindings across graph backends (#1252).

The FalkorDBLite verifier repository must write the canonical Neo4j shape
(``:Entity`` + ``is_verifier``, ``verifier_kind``/``verifier_params``, human key,
dashed uuid), fence every edge/flag write to one silo, stamp probe success on a
successful verification, and set the review props recall actually reads.
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest

from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import FalkorVerifierRepository
from menhir.infrastructure.graph_repository_contracts import VerifierRepositoryContract
from menhir.infrastructure.verifier_repository import (
    VerifierRepository,
    legacy_verifier_key_for,
    verifier_key_for,
)

pytestmark = pytest.mark.unit

_BINDING = {
    "kind": "shell",
    "params": {"cmd": "echo 1"},
    "register_subject": "Proj",
    "register_counter": "Tests",
    "namespace": "ns1",
}


class _StubRepo:
    def __init__(self, responses: list[list[dict[str, Any]]] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_kwargs: Any
    ) -> list[dict[str, Any]]:
        self.calls.append((query, dict(params or {})))
        if self.responses:
            return self.responses.pop(0)
        if "MERGE (v:Entity {is_verifier" in query:
            return [{"uuid": (params or {})["uuid"]}]
        return []


def _falkor(responses: list[list[dict[str, Any]]] | None = None) -> tuple[FalkorVerifierRepository, _StubRepo]:
    stub = _StubRepo(responses)
    return FalkorVerifierRepository(stub), stub


def test_upsert_writes_canonical_shape_after_legacy_adoption_attempts() -> None:
    repo, stub = _falkor()

    uuid = repo.upsert_verifier(**_BINDING)

    assert len(stub.calls) == 3
    adopt_entity_query, _ = stub.calls[0]
    adopt_verifier_query, adopt_params = stub.calls[1]
    merge_query, merge_params = stub.calls[2]
    assert "MATCH (v:Entity)" in adopt_entity_query
    assert "MATCH (v:Verifier)" in adopt_verifier_query
    assert "SET c = v" in adopt_verifier_query
    assert "DETACH DELETE v" in adopt_verifier_query

    expected_key = verifier_key_for("shell", {"cmd": "echo 1"}, "Proj", "Tests")
    assert merge_params["key"] == expected_key
    assert adopt_params["key"] == expected_key
    assert merge_params["legacy_key"] == legacy_verifier_key_for(
        "ns1", "shell", {"cmd": "echo 1"}, "Proj", "Tests"
    )
    assert merge_query.startswith("\n            MERGE (v:Entity {is_verifier: true")
    assert "v.verifier_kind = $kind" in merge_query
    assert "v.verifier_params = $params" in merge_query
    assert "MERGE (v:Verifier" not in merge_query
    assert merge_params["ns_stamped"] == "ns1"
    assert merge_params["group_id"] == "ns1"
    assert merge_params["uuid"].count("-") == 4
    assert merge_params["uuid"] == uuid


def test_upsert_default_namespace_matches_contract_default() -> None:
    repo, stub = _falkor()
    binding = {k: v for k, v in _BINDING.items() if k != "namespace"}

    repo.upsert_verifier(**binding)

    _, merge_params = stub.calls[2]
    assert merge_params["ns"] == "agent-status"
    assert merge_params["ns_stamped"] == "agent-status"
    assert merge_params["group_id"] == "agent-status"


def test_upsert_returns_adopted_legacy_uuid_without_merging() -> None:
    repo, stub = _falkor([[{"uuid": "legacy-uuid"}]])

    assert repo.upsert_verifier(**_BINDING) == "legacy-uuid"
    assert len(stub.calls) == 1


def test_neo4j_upsert_adopts_legacy_node_in_place() -> None:
    stub = _StubRepo([[{"uuid": "kept-uuid"}]])
    repo = VerifierRepository(stub)

    assert repo.upsert_verifier(**_BINDING) == "kept-uuid"
    assert len(stub.calls) == 1
    query, params = stub.calls[0]
    assert "SET v:Entity" in query
    assert "REMOVE v.kind, v.params_json, v:Verifier" in query
    assert "v.uuid = coalesce(v.uuid, $uuid)" in query
    assert params["group_id"] == "ns1"


def test_link_reference_uses_canonical_edge_with_namespace_fence() -> None:
    repo, stub = _falkor([[{"c": 1}]])

    assert repo.link_reference(belief_uuid="b1", register_uuid="r1") is True

    query, _ = stub.calls[0]
    assert "MERGE (b)-[rel:REFERENCES]->(r)" in query
    assert "REFERENCES_REGISTER" not in query
    assert "coalesce(b.namespace, '')" in query
    assert "coalesce(r.namespace, '')" in query


def test_ensure_verified_edge_fences_to_one_silo() -> None:
    repo, stub = _falkor([[{"c": 1}]])

    assert repo.ensure_verified_edge(register_uuid="r1", verifier_uuid="v1") is True

    query, _ = stub.calls[0]
    assert "MATCH (r:Entity {uuid: $r}), (v:Entity {uuid: $v})" in query
    assert "coalesce(v.namespace, '')" in query


def test_stamp_verifier_also_marks_probe_refreshed() -> None:
    repo, stub = _falkor()

    repo.stamp_verifier(verifier_uuid="v1", value=42.0, display="42", at="2026-12-12T00:00:00+00:00")

    query, _ = stub.calls[0]
    assert "MATCH (v:Entity {uuid: $v})" in query
    assert "v.last_verified_at = $at" in query
    assert "v.last_probe_at = $at" in query
    assert "v.last_probe_status = 'refreshed'" in query


def test_stamp_probe_rejects_success_claiming_status() -> None:
    repo, stub = _falkor()

    with pytest.raises(ValueError, match="cannot assert successful verification"):
        repo.stamp_probe(verifier_uuid="v1", status="refreshed", at="2026-12-12T00:00:00+00:00")
    assert stub.calls == []


def test_flag_referencing_beliefs_sets_recall_review_props_with_fences() -> None:
    repo, stub = _falkor([[{"flagged": 1}]])

    assert (
        repo.flag_referencing_beliefs(
            verifier_uuid="v1", new_value=43.0, display="43", at="2026-12-12T00:00:00+00:00"
        )
        == 1
    )

    query, params = stub.calls[0]
    assert "b.needs_review = true" in query
    assert "b.review_reason = 'verifier value changed to ' + $display" in query
    assert "b.review_flagged_at = $at" in query
    assert "verifier_stale" not in query
    assert non_derived_view_cypher("b") in query
    assert "[:REFERENCES|REFERENCES_REGISTER]" in query
    assert "coalesce(b.namespace, '')" in query
    assert "coalesce(reg.namespace, '')" in query
    assert params["display"] == "43"


def test_list_verifiers_reads_canonical_entity_nodes() -> None:
    repo, stub = _falkor([[{"uuid": "v1", "verifier_kind": "shell"}]])

    rows = repo.list_verifiers()

    query, _ = stub.calls[0]
    assert "MATCH (v:Entity {is_verifier: true})" in query
    assert rows == [{"uuid": "v1", "verifier_kind": "shell"}]


def test_falkor_verifier_signatures_match_contract() -> None:
    def public_signatures(cls: type) -> dict[str, inspect.Signature]:
        return {
            name: inspect.signature(member)
            for name, member in vars(cls).items()
            if not name.startswith("_") and inspect.isfunction(member)
        }

    contract = public_signatures(VerifierRepositoryContract)
    impl = public_signatures(FalkorVerifierRepository)
    assert set(contract) == set(impl)
    for name in sorted(contract):
        assert contract[name] == impl[name], name
