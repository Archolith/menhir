"""Offline parity checks for verifier bindings across graph backends (#1252).

The FalkorDBLite verifier repository must write the canonical Neo4j shape
(``:Entity`` + ``is_verifier``, ``verifier_kind``/``verifier_params``, human key,
dashed uuid), fence every edge/flag write to one silo, stamp probe success on a
successful verification, and set the review props recall actually reads.

Adoption selection (#1252 review): a stored conflicting key disqualifies even an
old ``:Verifier``; keyless nodes need the complete normalized binding including
params; an existing canonical node wins untouched; ambiguity fails before any
mutation; Falkor validates the original node and edges in the relabelling write.
"""

from __future__ import annotations

import hashlib
import inspect
from typing import Any

import pytest

from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.falkor_backend.lifecycle_and_repairs import FalkorVerifierRepository
from menhir.infrastructure.graph_repository_contracts import VerifierRepositoryContract
from menhir.infrastructure.verifier_repository import (
    VerifierRepository,
    legacy_verifier_key_for,
    legacy_verifier_keys_for,
    select_verifier_candidate,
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


def _candidate(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "labels": ["Verifier"],
        "uuid": "legacy-uuid",
        "is_verifier": False,
        "verifier_key": legacy_verifier_key_for("ns1", "shell", {"cmd": "echo 1"}, "Proj", "Tests"),
        "kind": "shell",
        "params_json": '{"cmd":"echo 1"}',
        "subject": "Proj",
        "counter": "Tests",
        "namespace": "ns1",
    }
    row.update(overrides)
    return row


def _select(candidates: list[dict[str, Any]], **binding: Any) -> tuple[str, dict[str, Any] | None]:
    merged = {
        "kind": "shell",
        "params": {"cmd": "echo 1"},
        "register_subject": "Proj",
        "register_counter": "Tests",
        "ns_normalized": "ns1",
        "ns_stamped": "ns1",
    }
    merged.update(binding)
    merged["key"] = verifier_key_for(
        merged["kind"], merged["params"], merged["register_subject"], merged["register_counter"]
    )
    merged["legacy_keys"] = legacy_verifier_keys_for(
        merged["ns_normalized"],
        merged["kind"],
        merged["params"],
        merged["register_subject"],
        merged["register_counter"],
    )
    return select_verifier_candidate(candidates, **merged)


def test_upsert_writes_canonical_shape_after_empty_phase1() -> None:
    repo, stub = _falkor()

    uuid = repo.upsert_verifier(**_BINDING)

    assert len(stub.calls) == 2
    phase1_query, phase1_params = stub.calls[0]
    merge_query, merge_params = stub.calls[1]
    assert "MATCH (v)" in phase1_query
    assert "labels(v) AS labels" in phase1_query
    assert phase1_params["key"] == verifier_key_for("shell", {"cmd": "echo 1"}, "Proj", "Tests")
    assert phase1_params["legacy_keys"] == legacy_verifier_keys_for(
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


def test_original_default_hashes_preserve_verifier_identity_on_both_backends() -> None:
    # Reproduce the pre-migration bytes independently of the production helpers.
    hashes = {
        prefix: hashlib.sha256((prefix + '|shell|Proj|Tests|{"cmd":"echo 1"}').encode()).hexdigest()
        for prefix in ("", "default")
    }
    for prefix, digest in hashes.items():
        for namespace in ("", "default"):
            for repository in (VerifierRepository, FalkorVerifierRepository):
                candidate = _candidate(namespace=prefix, verifier_key=digest)
                stub = _StubRepo([[candidate], [{"uuid": "legacy-uuid"}]])
                binding = {**_BINDING, "namespace": namespace}
                assert repository(stub).upsert_verifier(**binding) == "legacy-uuid"
                read, query_params = stub.calls[0]
                assert "v.verifier_key IN $legacy_keys" in read
                assert set(query_params["legacy_keys"]) == set(hashes.values())
                write, params = stub.calls[1]
                assert "MERGE" not in write and params["adopt_uuid"] == "legacy-uuid"
                assert params["ns_stamped"] == "default"
        assert _select([_candidate(namespace="ns1", verifier_key=digest)]) == ("create", None)


def test_competing_canonical_binding_is_checked_before_mutation() -> None:
    repo, stub = _falkor([[_candidate()], []])
    with pytest.raises(RuntimeError, match="competing binding"):
        repo.upsert_verifier(**_BINDING)
    assert len(stub.calls) == 2
    query, params = stub.calls[1]
    guard, write = query.split("SET v:Entity")
    assert "OPTIONAL MATCH (peer:Entity {verifier_key: $key, is_verifier: true})" in guard
    assert "peer <> v" in guard and "peer.namespace" in guard and "= $ns" in guard
    assert "WHERE competing = 0" in guard
    assert "v.verifier_key = $key" in write
    assert params["ns"] == "ns1"


def test_upsert_default_namespace_matches_contract_default() -> None:
    repo, stub = _falkor()
    binding = {k: v for k, v in _BINDING.items() if k != "namespace"}

    repo.upsert_verifier(**binding)

    _, merge_params = stub.calls[1]
    assert merge_params["ns"] == "agent-status"
    assert merge_params["ns_stamped"] == "agent-status"
    assert merge_params["group_id"] == "agent-status"


def test_upsert_returns_existing_canonical_without_mutating() -> None:
    canonical = _candidate(
        labels=["Entity"],
        uuid="canon-uuid",
        is_verifier=True,
        verifier_key=verifier_key_for("shell", {"cmd": "echo 1"}, "Proj", "Tests"),
    )
    repo, stub = _falkor([[canonical]])

    assert repo.upsert_verifier(**_BINDING) == "canon-uuid"
    assert len(stub.calls) == 1


def test_upsert_checks_identity_and_edges_in_the_only_write() -> None:
    repo, stub = _falkor([[_candidate(verifier_key=None)], [{"uuid": "legacy-uuid"}]])
    assert repo.upsert_verifier(**_BINDING) == "legacy-uuid"
    assert len(stub.calls) == 2
    query, params = stub.calls[1]
    assert params["stored_params"] == '{"cmd":"echo 1"}'
    assert params["stored_key"] is None
    assert params["expected_label"] == "Verifier"
    assert "size(matches) = 1" in query
    assert "type(rel) = 'VERIFIED_BY'" in query
    assert "'Entity' IN labels(other)" in query
    assert "other.namespace" in query and "other.group_id" in query
    assert "incoming = allowed" in query and "outgoing_count = 0" in query
    assert "SET v:Entity" in query and "REMOVE v:Verifier" in query
    assert not any(word in query for word in ("DELETE", "CREATE", "MERGE"))


def test_adoption_refuses_changed_identity_or_unsafe_edges() -> None:
    for result in ([], [{"uuid": "different"}], [{"uuid": "legacy-uuid"}] * 2):
        repo, stub = _falkor([[_candidate()], result])
        with pytest.raises(RuntimeError, match="refusing to adopt legacy verifier"):
            repo.upsert_verifier(**_BINDING)
        assert len(stub.calls) == 2


def test_prior_interrupted_copy_is_not_reported_as_success() -> None:
    canonical = _candidate(
        labels=["Entity"], is_verifier=True,
        verifier_key=verifier_key_for("shell", {"cmd": "echo 1"}, "Proj", "Tests"),
    )
    repo, stub = _falkor([[_candidate(), canonical]])
    with pytest.raises(RuntimeError, match="duplicate verifier UUID"):
        repo.upsert_verifier(**_BINDING)
    assert len(stub.calls) == 1


def test_retry_after_interruption_before_or_after_adoption() -> None:
    class InterruptedStore(_StubRepo):
        def execute(
            self, query: str, params: dict[str, Any] | None = None, **kwargs: Any
        ) -> list[dict[str, Any]]:
            if "SET v:Entity" in query and len(self.calls) == 1:
                self.calls.append((query, dict(params or {})))
                raise ConnectionError("interrupted")
            return super().execute(query, params, **kwargs)

    for committed in (False, True):
        observed = _candidate()
        if committed:
            observed.update(
                labels=["Entity"], is_verifier=True,
                verifier_key=verifier_key_for("shell", {"cmd": "echo 1"}, "Proj", "Tests"),
            )
        store = InterruptedStore([[_candidate()], [observed], [{"uuid": "legacy-uuid"}]])
        with pytest.raises(ConnectionError):
            FalkorVerifierRepository(store).upsert_verifier(**_BINDING)
        assert FalkorVerifierRepository(store).upsert_verifier(**_BINDING) == "legacy-uuid"
        assert len(store.calls) == (3 if committed else 4)


def test_neo4j_upsert_adopts_legacy_node_in_place() -> None:
    stub = _StubRepo([[_candidate(labels=["Entity"], namespace="")], [{"uuid": "kept-uuid"}]])
    # The seeded legacy node sits in the default silo (unstamped); adopt via default.
    stub.responses[0][0]["verifier_key"] = verifier_key_for(
        "shell", {"cmd": "echo 1"}, "Proj", "Tests"
    )
    repo = VerifierRepository(stub)
    binding = {k: v for k, v in _BINDING.items() if k != "namespace"}

    assert repo.upsert_verifier(**binding, namespace="default") == "kept-uuid"
    assert len(stub.calls) == 2
    query, params = stub.calls[1]
    assert "MATCH (v {uuid: $adopt_uuid})" in query
    assert "SET v:Entity" in query
    assert "REMOVE v.kind, v.params_json, v:Verifier" in query
    assert "coalesce(v.created_at," in query
    assert params["adopt_uuid"] == "legacy-uuid"
    assert params["group_id"] == ""


def test_neo4j_upsert_raises_when_adoption_produces_no_node() -> None:
    candidate = _candidate(labels=["Entity"], namespace="")
    candidate["verifier_key"] = verifier_key_for("shell", {"cmd": "echo 1"}, "Proj", "Tests")
    stub = _StubRepo([[candidate], []])
    repo = VerifierRepository(stub)

    with pytest.raises(RuntimeError, match="adoption produced no node"):
        repo.upsert_verifier(
            kind="shell", params={"cmd": "echo 1"}, register_subject="Proj",
            register_counter="Tests", namespace="default",
        )


def test_select_disqualifies_conflicting_key_verifier_without_is_verifier() -> None:
    # Binding A (params echo 2) stored as an old :Verifier with A's SHA key and no
    # is_verifier; upserting binding B (echo 1) must not adopt A over.
    a_sha = legacy_verifier_key_for("ns1", "shell", {"cmd": "echo 2"}, "Proj", "Tests")
    candidate_a = _candidate(
        uuid="a-uuid",
        verifier_key=a_sha,
        params_json='{"cmd":"echo 2"}',
        is_verifier=False,
    )
    candidate_b = _candidate(uuid="b-uuid")

    decision, chosen = _select([candidate_a, candidate_b])

    assert decision == "adopt"
    assert (chosen or {})["uuid"] == "b-uuid"


def test_select_keyless_fallback_requires_normalized_params_match() -> None:
    keyless_a = _candidate(
        uuid="a-uuid", verifier_key=None, params_json='{"cmd": "echo 2"}', is_verifier=False
    )
    keyless_b = _candidate(
        uuid="b-uuid", verifier_key=None, params_json='{"cmd": "echo 1"}', is_verifier=False
    )

    decision, chosen = _select([keyless_a, keyless_b])

    assert decision == "adopt"
    assert (chosen or {})["uuid"] == "b-uuid"


def test_select_ambiguous_adoptable_duplicates_fail() -> None:
    one = _candidate(uuid="one")
    two = _candidate(uuid="two")

    with pytest.raises(ValueError, match="ambiguous legacy verifier bindings"):
        _select([one, two])


def test_select_wrong_label_and_wrong_silo_are_disqualified() -> None:
    wrong_label = _candidate(labels=["Episodic"])
    wrong_silo = _candidate(uuid="other-silo", namespace="")
    named_silo_keyless = _candidate(uuid="keyless", verifier_key=None)

    decision, chosen = _select([wrong_label, wrong_silo, named_silo_keyless])

    assert decision == "adopt"
    assert (chosen or {})["uuid"] == "keyless"

    # The unstamped (default-silo) node is adopted only by a default-silo upsert.
    decision_default, chosen_default = _select(
        [wrong_silo], ns_normalized="default", ns_stamped="default"
    )
    # wrong_silo still carries the ns1 legacy SHA, which conflicts for a default
    # upsert of the same binding (different legacy key) -> disqualified -> create.
    assert decision_default == "create"
    assert chosen_default is None


def test_select_prefers_canonical_over_coexisting_legacy() -> None:
    canonical = _candidate(
        labels=["Entity"],
        uuid="canon-uuid",
        is_verifier=True,
        verifier_key=verifier_key_for("shell", {"cmd": "echo 1"}, "Proj", "Tests"),
    )
    legacy = _candidate(uuid="legacy-uuid")

    decision, chosen = _select([legacy, canonical])

    assert decision == "canonical"
    assert (chosen or {})["uuid"] == "canon-uuid"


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
    assert (
        "b.review_reason = string.join(CASE WHEN $display IS NULL THEN null "
        "ELSE ['verifier value changed to ', $display] END, '')"
    ) in query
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
