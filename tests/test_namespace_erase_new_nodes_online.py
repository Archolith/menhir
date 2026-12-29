"""Online tests: a node of any type added after the namespace erase listing is refused (ADR 0028 decision 6).

Scenario T2 of ``test_namespace_erase_members_online.py``, which owns the seeds and helpers. It is a
file of its own because CI hands a whole file to one worker and this one test is minutes long.
"""

from __future__ import annotations

import pytest

from menhir.infrastructure.namespace_erase_members import ErasureUnlistedMembersError
from tests.test_namespace_erase_members_online import (  # noqa: F401  (fixtures)
    _attempt,
    _create,
    _graph,
    _list,
    _Rig,
    _seed_all,
    engine,
    guard_rig,
    rig,
)

pytestmark = pytest.mark.online

_E = "group_id: $ns, namespace: $ns, test_tag: $tag"
_WA = "MATCH (wa:WorkArtifact {artifact_uuid: $t + '-wa'}) CREATE (wa)-"
#: label -> (which delete removes it, Cypher that adds one unlisted node of it to a ``_seed_all`` graph)
_NEW_NODES: dict[str, tuple[str, str]] = {
    "Episodic": ("delete", f"CREATE (:Episodic {{uuid: $u, {_E}}})"),
    "Entity": ("delete", f"CREATE (:Entity {{uuid: $u, name: 'x', {_E}}})"),
    "Todo": ("delete", "CREATE (:Todo {uuid: $u, namespace: $ns, title: 'x', test_tag: $tag})"),
    "TodoLocation": (
        "delete",
        "MATCH (td:Todo {uuid: $t + '-todo'}) CREATE (td)-[:HAS_LOCATION]->"
        "(:TodoLocation {ordinal: 9, project: 'p', path: 'z.py', kind: 'file', test_tag: $tag})",
    ),
    "WorkArtifact": ("delete", f"CREATE (:WorkArtifact {{artifact_uuid: $u, {_E}}})"),
    "ArtifactSource": (
        "delete", _WA + "[:EMBODIED_IN]->(:ArtifactSource {source_uuid: $u, namespace: $ns, test_tag: $tag})"),
    "ArtifactLocation": (
        "delete",
        _WA + "[:HAS_LOCATION]->(:ArtifactLocation {ordinal: 9, project: 'p', path: 'z.md', kind: 'file', "
        "test_tag: $tag})",
    ),
    "OpenQuestion": (
        "delete", _WA + "[:HAS_OPEN_QUESTION]->(:OpenQuestion {question_uuid: $u, namespace: $ns, test_tag: $tag})"),
    "ArtifactDeclaration": (
        "delete",
        _WA + "[:DECLARES]->(:ArtifactDeclaration {declaration_uuid: $u, namespace: $ns, test_tag: $tag})",
    ),
    "TypedAssertion": ("delete", f"CREATE (:TypedAssertion {{assertion_id: $u, assertion_key: $u, {_E}}})"),
    "TypedAssertionHead": ("delete", f"CREATE (:TypedAssertionHead {{source_key: $u, {_E}}})"),
    "TypedEventAssertion": ("delete", f"CREATE (:TypedEventAssertion {{assertion_id: $u, {_E}}})"),
    "TypedEventAssertionHead": ("delete", f"CREATE (:TypedEventAssertionHead {{source_key: $u, {_E}}})"),
    "DerivedRederiveRepair": (
        "delete", f"CREATE (:DerivedRederiveRepair {{repair_key: $u, status: 'pending', {_E}}})"),
    "EvidencePublicationIntent": ("delete", f"CREATE (:EvidencePublicationIntent {{intent_key: $u, {_E}}})"),
    "CountingFlagState": (
        "delete", "CREATE (:CountingFlagState {namespace_key: $u, group_id: $ns, test_tag: $tag})"),
    "TurnEvidence": ("purge", "CREATE (:TurnEvidence {turn_id: $u, namespace: $ns, test_tag: $tag})"),
    "TypedAssertion(purge)": ("purge", f"CREATE (:TypedAssertion {{assertion_id: $u, assertion_key: $u, {_E}}})"),
    "TypedAssertionHead(purge)": (
        "purge",
        "MATCH (a:TypedAssertion {assertion_id: $t + '-as'}) "
        f"CREATE (:TypedAssertionHead {{source_key: $u, {_E}}})-[:HAS_VERSION]->(a)",
    ),
    "TypedEventAssertion(purge)": ("purge", f"CREATE (:TypedEventAssertion {{assertion_id: $u, {_E}}})"),
    "TypedEventAssertionHead(purge)": (
        "purge",
        "MATCH (a:TypedEventAssertion {assertion_id: $t + '-ev'}) "
        f"CREATE (:TypedEventAssertionHead {{source_key: $u, {_E}}})-[:HAS_VERSION]->(a)",
    ),
    "OutsideAssertion": (
        "purge",
        "MATCH (turn:TurnEvidence {turn_id: $t + '-t1'}) CREATE (turn)-[:FOUNDS]->"
        "(:TypedAssertion {assertion_id: $u, assertion_key: $u, namespace: $other, group_id: $other, "
        "test_tag: $tag})",
    ),
    "AssertionRebind": (
        "purge",
        "CREATE (:AssertionRebind {rebind_key: $u, assertion_id: $t + '-out', namespace: $other, test_tag: $tag})",
    ),
    "ScalarProjectionRepair": (
        "purge",
        f"CREATE (:ScalarProjectionRepair {{repair_key: $u, operation_id: 'another-op:1', status: 'pending', {_E}}})",
    ),
    "ViewProjectionRepair": (
        "purge",
        f"CREATE (:ViewProjectionRepair {{repair_key: $u, operation_id: 'another-op:1', status: 'pending', {_E}}})",
    ),
}


@pytest.mark.parametrize("label", sorted(_NEW_NODES))
def test_a_node_added_after_listing_is_refused_and_the_graph_is_unchanged(
    rig: _Rig,  # noqa: F811  (a fixture argument)
    label: str,
) -> None:
    which, create = _NEW_NODES[label]
    _seed_all(rig)
    members = _list(rig)
    _create(rig, create, u=f"{rig.tag}-new", t=rig.tag, other=f"{rig.tag}-other")
    before = _graph(rig)
    attempt = _attempt(rig, members)
    with pytest.raises(ErasureUnlistedMembersError):
        if which == "delete":
            rig.adapter.delete_namespace(rig.ns, namespace=rig.ns, attempt=attempt)
        else:
            rig.adapter.purge_turn_evidence(rig.ns, attempt=attempt)
    assert _graph(rig) == before
