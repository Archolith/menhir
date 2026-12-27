"""Online tests for the namespace erase member list and its enforcement (ADR 0028 decision 6).

Both engines (Neo4j through ``test_neo4j_repo``, FalkorDBLite per test), the real adapter and the
real statements. Marked ``online``: CI runs them, they skip locally without infrastructure. Every
node carries a per-test tag and the rig cleans up after itself.

Scenario to test map: T1 ``test_the_list_covers_everything_*``; T2 ``test_a_node_added_after_listing_*``
and ``test_a_node_without_identity_*``; T3 ``test_without_a_new_node_the_result_matches_no_members``;
T4 ``test_retry_*``; T5 ``test_a_node_added_between_check_and_statement_*`` and
``test_three_changing_rounds_*``; T6 ``test_watermarks_and_read_markers_created_after_listing_*``;
T8 ``test_the_list_and_the_error_hold_no_raw_text``.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from menhir.infrastructure.erasure_attempt_guard import ErasureAttempt
from menhir.infrastructure.namespace_erase_members import (
    WATERMARK_LABELS,
    ErasureMembersChangedError,
    ErasureUnlistedMembersError,
    NamespaceMembers,
    identity_cypher,
    member_hash,
)
from tests.test_erasure_attempt_guard_online import (  # noqa: F401  (fixtures)
    _Rig,
    _seed_fence,
    engine,
)
from tests.test_erasure_attempt_guard_online import rig as guard_rig  # noqa: F401  (fixture)

OP = "op-members-online"
_HASH = re.compile(r"^[A-Za-z]+\|[0-9a-f]{64}$")

pytestmark = pytest.mark.online


@pytest.fixture
def rig(guard_rig: Any) -> Any:  # noqa: F811  (a real argument, so pytest sees the engine parameters)
    guard = guard_rig
    yield guard
    # rows the deletes themselves wrote (repairs of this operation) and the other namespace's data
    guard.repo.execute(
        "MATCH (n) WHERE n.operation_id STARTS WITH $op OR n.namespace = $other OR n.group_id = $other "
        "DETACH DELETE n",
        params={"op": OP, "other": f"{guard.tag}-other"},
    )


def _create(rig: _Rig, cypher: str, **params: Any) -> None:
    rig.repo.execute(cypher, params={"tag": rig.tag, "ns": rig.ns, **params})


def _seed(rig: _Rig, episodes: int = 1) -> None:
    """One node of each label the two deletes remove, all scoped to the rig."""
    t = rig.tag
    for i in range(episodes):
        _create(rig, "CREATE (:Episodic {uuid: $u, group_id: $ns, namespace: $ns, test_tag: $tag})",
                u=f"{t}-ep{i}")
    _create(rig, "CREATE (:Entity {uuid: $u, name: 'e', group_id: $ns, namespace: $ns, test_tag: $tag})",
            u=f"{t}-en")
    _create(rig, "CREATE (:WorkArtifact {artifact_uuid: $u, group_id: $ns, namespace: $ns, test_tag: $tag})",
            u=f"{t}-wa")
    _create(rig, "CREATE (:TurnEvidence {turn_id: $u, namespace: $ns, test_tag: $tag})", u=f"{t}-t1")
    _create(
        rig,
        "CREATE (a:TypedAssertion {assertion_id: $a, assertion_key: $a, namespace: $ns, group_id: $ns, "
        "test_tag: $tag}) "
        "CREATE (h:TypedAssertionHead {source_key: $h, namespace: $ns, group_id: $ns, test_tag: $tag}) "
        "CREATE (h)-[:HAS_VERSION]->(a)",
        a=f"{t}-as", h=f"{t}-head",
    )


def _seed_all(rig: _Rig) -> None:
    """One node of every type the two deletes can remove, in the property shapes the writers use.

    Includes a dependent view in another namespace (with its own watermark), an assertion outside
    the namespace founded by a doomed turn (with head and rebind), a stale repair of another
    operation, the four watermarks, a publication intent and a counting flag state.
    """
    t, other = rig.tag, f"{rig.tag}-other"
    c = lambda cypher, **p: _create(rig, cypher, other=other, t=t, **p)  # noqa: E731
    c("CREATE (:Episodic {uuid: $t + '-ep0', group_id: $ns, namespace: $ns, name: 'ep', test_tag: $tag}) "
      "CREATE (:Episodic {uuid: $t + '-ep1', group_id: $ns, namespace: $ns, name: 'ep', test_tag: $tag}) "
      "CREATE (:Entity {uuid: $t + '-en', name: 'e', group_id: $ns, namespace: $ns, test_tag: $tag})")
    c("CREATE (td:Todo {uuid: $t + '-todo', namespace: $ns, title: 'x', test_tag: $tag}) "
      "CREATE (td)-[:HAS_LOCATION]->(:TodoLocation {ordinal: 0, project: 'p', path: 'a.py', kind: 'file', "
      "test_tag: $tag})")
    c("CREATE (wa:WorkArtifact {artifact_uuid: $t + '-wa', namespace: $ns, group_id: $ns, test_tag: $tag}) "
      "CREATE (wa)-[:EMBODIED_IN]->(:ArtifactSource {source_uuid: $t + '-src', namespace: $ns, test_tag: $tag}) "
      "CREATE (wa)-[:HAS_LOCATION]->(:ArtifactLocation {ordinal: 0, project: 'p', path: 'a.md', kind: 'file', "
      "test_tag: $tag}) "
      "CREATE (wa)-[:HAS_OPEN_QUESTION]->(:OpenQuestion {question_uuid: $t + '-q', namespace: $ns, test_tag: $tag}) "
      "CREATE (wa)-[:DECLARES]->(:ArtifactDeclaration {declaration_uuid: $t + '-decl', namespace: $ns, "
      "test_tag: $tag})")
    c("CREATE (:TurnEvidence {turn_id: $t + '-t1', namespace: $ns, test_tag: $tag}) "
      "CREATE (:TypedReadMarker {marker_key: 'scalar:' + $t + '-t1', namespace: $ns, test_tag: $tag}) "
      "CREATE (:TypedReadMarker {marker_key: 'event:' + $t + '-t1', namespace: $ns, test_tag: $tag})")
    c("CREATE (a:TypedAssertion {assertion_id: $t + '-as', assertion_key: $t + '-as', namespace: $ns, "
      "group_id: $ns, subject_uuid: $t + '-en', episode_uuid: $t + '-ep0', test_tag: $tag}) "
      "CREATE (h:TypedAssertionHead {source_key: $t + '-head', namespace: $ns, group_id: $ns, test_tag: $tag}) "
      "CREATE (h)-[:HAS_VERSION]->(a)")
    c("CREATE (a:TypedEventAssertion {assertion_id: $t + '-ev', namespace: $ns, group_id: $ns, test_tag: $tag}) "
      "CREATE (h:TypedEventAssertionHead {source_key: $t + '-evhead', namespace: $ns, group_id: $ns, "
      "test_tag: $tag}) CREATE (h)-[:HAS_VERSION]->(a)")
    c("MATCH (turn:TurnEvidence {turn_id: $t + '-t1'}) "
      "CREATE (turn)-[:FOUNDS]->(a:TypedAssertion {assertion_id: $t + '-out', assertion_key: $t + '-out', "
      "namespace: $other, group_id: $other, test_tag: $tag}) "
      "CREATE (h:TypedAssertionHead {source_key: $t + '-outhead', namespace: $other, group_id: $other, "
      "test_tag: $tag}) CREATE (h)-[:HAS_VERSION]->(a) "
      "CREATE (:AssertionRebind {rebind_key: $t + '-rebind', assertion_id: $t + '-out', namespace: $other, "
      "test_tag: $tag})")
    c("CREATE (:ScalarProjectionRepair {repair_key: $t + '-stale', operation_id: 'other-op:1', namespace: $ns, "
      "group_id: $ns, status: 'pending', test_tag: $tag}) "
      "CREATE (:DerivedRederiveRepair {repair_key: $t + '-rederive', namespace: $ns, group_id: $ns, "
      "status: 'pending', test_tag: $tag})")
    for label in WATERMARK_LABELS:
        c(f"CREATE (:{label} {{group_id: $ns, namespace: $ns, test_tag: $tag}})")
    c("CREATE (:EvidencePublicationIntent {intent_key: $t + '-intent', group_id: $ns, namespace: $ns, "
      "test_tag: $tag}) "
      "CREATE (:CountingFlagState {namespace_key: $ns, group_id: $ns, test_tag: $tag})")
    c("CREATE (:Entity {uuid: $t + '-view', name: 'v', is_view: true, view_kind: 'scalar_state', "
      "episode_uuids: [$t + '-ep0'], group_id: $other, namespace: $other, test_tag: $tag}) "
      "CREATE (:ConsolidationWatermark {group_id: $other, namespace: $other, test_tag: $tag})")


def _list(rig: _Rig) -> NamespaceMembers:
    return rig.adapter.capture_namespace_members(rig.ns, namespace=rig.ns)


def _attempt(rig: _Rig, members: NamespaceMembers | None, attempt_id: str = "A") -> ErasureAttempt:
    _seed_fence(rig, OP, attempt_id)
    return ErasureAttempt(op_id=OP, attempt_id=attempt_id, sealed=True, members=members)


def _erase(rig: _Rig, attempt: ErasureAttempt | None) -> None:
    rig.adapter.delete_namespace(rig.ns, namespace=rig.ns, attempt=attempt)
    rig.adapter.purge_turn_evidence(rig.ns, attempt=attempt)


def _identities(rig: _Rig) -> dict[str, list[str]]:
    """Identity of every tagged node (by the identity table itself), grouped by label set.

    Also by uuid: an erase that blanks a dependent View drops its ``test_tag`` but keeps the node.
    """
    rows = rig.repo.execute(
        "MATCH (n) WHERE n.test_tag = $tag OR n.uuid STARTS WITH $tag "
        f"RETURN {identity_cypher('n')} AS identity, labels(n) AS labels",
        params={"tag": rig.tag},
    )
    return {str(r["identity"]): sorted(r["labels"]) for r in rows if r["identity"] is not None}


def _graph(rig: _Rig) -> tuple[Any, ...]:
    """The rig's snapshot without the fence node (its lock fields and generation change by design)."""
    nodes, rels = rig.snapshot()
    return (
        tuple(n for n in nodes if "EvidenceNamespaceFence" not in n[0]),
        tuple(r for r in rels),
    )


def _remaining_labels(rig: _Rig) -> list[list[str]]:
    rows = rig.repo.execute(
        "MATCH (n) WHERE n.test_tag = $tag RETURN labels(n) AS labels", params={"tag": rig.tag}
    )
    return sorted(sorted(r["labels"]) for r in rows)


# ---------------------------------------------------------------------------------------------
# T1, T3, T8
# ---------------------------------------------------------------------------------------------
_FIXED_KINDS = {"Watermarks", "CountingFlagState", "TypedReadMarker"}


_LISTED_KINDS = {"Watermarks", "CountingFlagState", "TypedReadMarker", "TurnEvidence", "TypedAssertion",
                 "AssertionRebind", "DerivedRederiveRepair", "EvidencePublicationIntent", "ArtifactLocation",
                 "TodoLocation", "WorkArtifact", "OpenQuestion", "ArtifactDeclaration", "ArtifactSource",
                 "TypedEventAssertion"}


def _foreign(rig: _Rig) -> set[str]:
    """The assertion in another namespace founded by a doomed turn, its head and its rebind."""
    t = rig.tag
    return {member_hash(i) for i in (
        f"TypedAssertion|{t}-out", f"TypedAssertionHead|{t}-outhead", f"AssertionRebind|{t}-rebind")}


def _removed_hashes(rig: _Rig, before: dict[str, list[str]]) -> set[str]:
    return {member_hash(i) for i in set(before) - set(_identities(rig))}


def test_the_list_covers_everything_the_two_deletes_removed_in_the_real_order(rig: _Rig) -> None:
    _seed_all(rig)
    members = _list(rig)
    before = _identities(rig)
    assert before, "the seed produced identities"
    attempt = _attempt(rig, members)
    _erase(rig, attempt)  # the service's order: namespace delete, then turn purge
    removed = _removed_hashes(rig, before)
    assert removed, "the erase removed nodes"
    assert not removed - members.graph_members, "a removed node was not listed"
    # The namespace delete removes the turns first, so the turn purge no longer finds the assertion
    # in another namespace they founded, its head and its rebind: listed, but left behind (today's
    # behaviour, not changed here). Everything else listed was removed, apart from fixed members.
    extra = members.graph_members - removed
    foreign = _foreign(rig)
    assert foreign <= extra
    assert {h.split("|", 1)[0] for h in extra - foreign} <= _FIXED_KINDS, extra - foreign
    assert members.unidentified == 0
    assert _LISTED_KINDS <= {h.split("|", 1)[0] for h in members.graph_members}


def test_the_turn_purge_alone_removes_the_foreign_assertion_and_all_of_it_is_listed(rig: _Rig) -> None:
    _seed_all(rig)
    members = _list(rig)
    before = _identities(rig)
    rig.adapter.purge_turn_evidence(rig.ns, attempt=_attempt(rig, members))
    removed = _removed_hashes(rig, before)
    assert _foreign(rig) <= removed
    assert not removed - members.graph_members, "a removed node was not listed"


def test_without_a_new_node_the_result_matches_no_members(rig: _Rig) -> None:
    _seed(rig)
    _erase(rig, _attempt(rig, _list(rig)))
    with_members = _remaining_labels(rig)
    _seed(rig)
    _erase(rig, _attempt(rig, None))
    assert _remaining_labels(rig) == with_members


def test_the_list_and_the_error_hold_no_raw_text(rig: _Rig) -> None:
    _seed(rig)
    members = _list(rig)
    assert members.graph_members and all(_HASH.match(h) for h in members.graph_members)
    for raw in (rig.tag, rig.ns):
        assert not any(raw in h for h in members.graph_members)
    _create(rig, "CREATE (:Episodic {uuid: $u, group_id: $ns, namespace: $ns, test_tag: $tag})", u=f"{rig.tag}-late")
    with pytest.raises(ErasureUnlistedMembersError) as caught:
        rig.adapter.delete_namespace(rig.ns, namespace=rig.ns, attempt=_attempt(rig, members))
    for raw in (rig.tag, rig.ns, "Episodic"):
        assert raw not in str(caught.value)


# ---------------------------------------------------------------------------------------------
# T2: a node added after the listing is refused and nothing else changes
# ---------------------------------------------------------------------------------------------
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
def test_a_node_added_after_listing_is_refused_and_the_graph_is_unchanged(rig: _Rig, label: str) -> None:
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


def test_a_node_without_identity_is_refused_the_same_way(rig: _Rig) -> None:
    _seed(rig)
    members = _list(rig)
    _create(rig, "CREATE (:NoIdentityLabel {group_id: $ns, namespace: $ns, test_tag: $tag})")
    before = _graph(rig)
    with pytest.raises(ErasureUnlistedMembersError) as caught:
        rig.adapter.delete_namespace(rig.ns, namespace=rig.ns, attempt=_attempt(rig, members))
    assert caught.value.unidentified >= 1
    assert _graph(rig) == before


# ---------------------------------------------------------------------------------------------
# T4: a crash between the deletes
# ---------------------------------------------------------------------------------------------
def test_retry_with_the_original_list_succeeds_and_another_operations_repair_is_refused(rig: _Rig) -> None:
    _seed_all(rig)
    members = _list(rig)
    rig.adapter.delete_namespace(rig.ns, namespace=rig.ns, attempt=_attempt(rig, members, "A"))
    own = rig.repo.execute(
        "MATCH (r) WHERE (r:ScalarProjectionRepair OR r:ViewProjectionRepair) AND r.operation_id STARTS WITH $op "
        "RETURN count(r) AS n",
        params={"op": OP},
    )
    assert own[0]["n"] >= 1, "delete 1 wrote repair rows of its own operation before the retry"
    # the process crashed before the turn purge; the retry is a new attempt with the same list
    retry = _attempt(rig, members, "B")
    _create(
        rig,
        "CREATE (:ScalarProjectionRepair {repair_key: $k, operation_id: 'another-op:1', namespace: $ns, "
        "group_id: $ns, status: 'pending', test_tag: $tag})",
        k=f"{rig.tag}-foreign",
    )
    with pytest.raises(ErasureUnlistedMembersError):
        rig.adapter.purge_turn_evidence(rig.ns, attempt=retry)
    rig.repo.execute(
        "MATCH (n:ScalarProjectionRepair {repair_key: $k}) DETACH DELETE n", params={"k": f"{rig.tag}-foreign"}
    )
    rig.adapter.delete_namespace(rig.ns, namespace=rig.ns, attempt=retry)
    rig.adapter.purge_turn_evidence(rig.ns, attempt=retry)
    left = {i for i in _identities(rig) if not i.startswith(f"uuid|{rig.tag}-view")}
    # Left by every namespace erase today, with or without a list: the namespace delete removes the
    # turns first, so the turn purge finds neither their read markers nor what they founded elsewhere.
    left -= {i for i in left if i.startswith(("Watermarks|", "TypedReadMarker|"))
             or "-other" in i or "-out" in i or "-rebind" in i}
    assert not left, left


# ---------------------------------------------------------------------------------------------
# T5: the doomed set changes between the check and the statement
# ---------------------------------------------------------------------------------------------
def _after_check(
    monkeypatch: pytest.MonkeyPatch, action: Any, module_name: str = "memory_queries_namespace_erase"
) -> list[int]:
    """Run ``action(round_number)`` right after the Python check of one of the deletes."""
    import importlib

    module = importlib.import_module(f"menhir.infrastructure.{module_name}")
    real = module.check_rows
    rounds: list[int] = []

    def wrapped(*args: Any, **kwargs: Any) -> None:
        rounds.append(len(rounds) + 1)  # counted first, so a refused round counts too
        real(*args, **kwargs)
        action(rounds[-1])

    monkeypatch.setattr(module, "check_rows", wrapped)
    return rounds


def test_a_node_added_between_check_and_statement_deletes_nothing_and_is_refused_next_round(
    rig: _Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(rig)
    members = _list(rig)
    attempt = _attempt(rig, members)

    def add(round_number: int) -> None:
        if round_number == 1:
            _create(rig, "CREATE (:Episodic {uuid: $u, group_id: $ns, namespace: $ns, test_tag: $tag})",
                    u=f"{rig.tag}-racer")

    rounds = _after_check(monkeypatch, add)
    with pytest.raises(ErasureUnlistedMembersError):
        rig.adapter.delete_namespace(rig.ns, namespace=rig.ns, attempt=attempt)
    assert len(rounds) == 2, "round 1 closed the gate, round 2 selected and refused the new node"
    assert any(i.endswith("-racer") or "racer" in i for i in _identities(rig)), "the racing node survived"
    assert f"{rig.tag}-en" in " ".join(_identities(rig)), "nothing was deleted"


def test_a_turn_added_between_check_and_the_turn_purge_is_never_deleted_unlisted(
    rig: _Rig, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neo4j: the gate closes and the next round refuses. Falkor: only the checked ids are deleted."""
    _seed_all(rig)
    members = _list(rig)
    attempt = _attempt(rig, members)
    kind = request.getfixturevalue("engine")
    module_name = (
        "turn_evidence_repository_purge" if kind == "neo4j" else "falkor_backend._turn_evidence_cypher_purge"
    )

    def add(round_number: int) -> None:
        if round_number == 1:
            _create(rig, "CREATE (:TurnEvidence {turn_id: $u, namespace: $ns, test_tag: $tag})",
                    u=f"{rig.tag}-racer")

    rounds = _after_check(monkeypatch, add, module_name)
    if kind == "neo4j":
        with pytest.raises(ErasureUnlistedMembersError):
            rig.adapter.purge_turn_evidence(rig.ns, attempt=attempt)
        assert len(rounds) == 2
        assert any("racer" in i for i in _identities(rig)), "nothing was deleted"
        assert any(f"{rig.tag}-t1" in i for i in _identities(rig)), "the listed turn survived the refusal"
    else:
        rig.adapter.purge_turn_evidence(rig.ns, attempt=attempt)
        assert any("racer" in i for i in _identities(rig)), "the node added after the check survives"
        assert not any(f"{rig.tag}-t1" in i for i in _identities(rig)), "the listed turn was purged"


def test_three_changing_rounds_raise_members_changed(rig: _Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    _seed(rig, episodes=5)
    members = _list(rig)
    attempt = _attempt(rig, members)

    def remove_one(round_number: int) -> None:
        _create(rig, "MATCH (n:Episodic {uuid: $u}) DETACH DELETE n", u=f"{rig.tag}-ep{round_number - 1}")

    rounds = _after_check(monkeypatch, remove_one)
    with pytest.raises(ErasureMembersChangedError):
        rig.adapter.delete_namespace(rig.ns, namespace=rig.ns, attempt=attempt)
    assert len(rounds) == 3
    remaining = _identities(rig)
    assert any(f"{rig.tag}-en" in i for i in remaining), "the gate kept the other nodes"


# ---------------------------------------------------------------------------------------------
# T6
# ---------------------------------------------------------------------------------------------
def test_watermarks_and_read_markers_created_after_listing_do_not_block(rig: _Rig) -> None:
    _seed(rig)
    members = _list(rig)
    _create(rig, "CREATE (:ConsolidationWatermark {group_id: $ns, test_tag: $tag})")
    _create(rig, "CREATE (:TypedReadMarker {marker_key: $k, test_tag: $tag})", k=f"scalar:{rig.tag}-t1")
    _erase(rig, _attempt(rig, members))
    assert not [i for i in _identities(rig) if i.startswith(("Watermarks|", "uuid|"))]


# ---------------------------------------------------------------------------------------------
# Follow-up fixes: blank keys, the namespace delete's turns, location identity, the purge count
# ---------------------------------------------------------------------------------------------
def test_a_turn_added_after_listing_is_refused_by_the_namespace_delete(rig: _Rig) -> None:
    _seed_all(rig)
    members = _list(rig)
    _create(rig, "CREATE (:TurnEvidence {turn_id: $u, namespace: $ns, test_tag: $tag})", u=f"{rig.tag}-late")
    before = _graph(rig)
    with pytest.raises(ErasureUnlistedMembersError):
        rig.adapter.delete_namespace(rig.ns, namespace=rig.ns, attempt=_attempt(rig, members))
    assert _graph(rig) == before


@pytest.mark.parametrize("blank", ["", "   ", "\t \n"], ids=["empty", "spaces", "tab-newline"])
def test_an_unlisted_node_with_a_blank_uuid_is_refused_by_the_namespace_delete(rig: _Rig, blank: str) -> None:
    _seed(rig)
    members = _list(rig)
    _create(rig, "CREATE (:Episodic {uuid: $u, group_id: $ns, namespace: $ns, test_tag: $tag})", u=blank)
    before = _graph(rig)
    with pytest.raises(ErasureUnlistedMembersError) as caught:
        rig.adapter.delete_namespace(rig.ns, namespace=rig.ns, attempt=_attempt(rig, members))
    assert caught.value.unidentified >= 1, "a blank uuid is no identity"
    assert _graph(rig) == before


@pytest.mark.parametrize(
    ("turn_id", "turn_key"), [(None, None), ("", "  "), ("  ", None), (None, "\t")],
    ids=["neither", "both-blank", "blank-id", "blank-key"],
)
def test_a_turn_with_neither_turn_id_nor_turn_key_is_refused_by_the_turn_purge(
    rig: _Rig, turn_id: str | None, turn_key: str | None
) -> None:
    _seed(rig)
    members = _list(rig)
    _create(rig, "CREATE (:TurnEvidence {turn_id: $i, turn_key: $k, namespace: $ns, test_tag: $tag})",
            i=turn_id, k=turn_key)
    before = _graph(rig)
    with pytest.raises(ErasureUnlistedMembersError) as caught:
        rig.adapter.purge_turn_evidence(rig.ns, attempt=_attempt(rig, members))
    assert caught.value.unidentified >= 1
    assert _graph(rig) == before


def test_a_blank_turn_id_falls_through_to_the_turn_key(rig: _Rig) -> None:
    _create(rig, "CREATE (:TurnEvidence {turn_id: '  ', turn_key: $k, namespace: $ns, test_tag: $tag})",
            k=f"{rig.tag}-key")
    assert f"TurnEvidence|{rig.tag}-key" in _identities(rig)


def test_a_location_path_with_backslash_quotes_and_newline_is_listed_and_erased(rig: _Rig) -> None:
    path = "a\\b'c\"d\ne.md"
    _seed(rig)
    _create(
        rig,
        "MATCH (wa:WorkArtifact {artifact_uuid: $t + '-wa'}) CREATE (wa)-[:HAS_LOCATION]->"
        "(:ArtifactLocation {ordinal: 3, project: 'p', path: $p, kind: 'file', test_tag: $tag})",
        t=rig.tag, p=path,
    )
    members = _list(rig)
    mine = [i for i in _identities(rig) if i.startswith("ArtifactLocation|") and path in i]
    assert len(mine) == 1
    assert member_hash(mine[0]) in members.graph_members
    # the namespace delete removes locations; the turn purge is not needed for this check
    rig.adapter.delete_namespace(rig.ns, namespace=rig.ns, attempt=_attempt(rig, members))
    assert not [i for i in _identities(rig) if i.startswith("ArtifactLocation|")]


def test_a_location_with_two_owners_has_one_identity_whatever_order_they_were_made_in(rig: _Rig) -> None:
    a1, a2 = f"{rig.tag}-a1", f"{rig.tag}-a2"
    for owner in (a1, a2):
        _create(rig, "CREATE (:WorkArtifact {artifact_uuid: $u, group_id: $ns, namespace: $ns, test_tag: $tag})",
                u=owner)
    fields = "{ordinal: 0, project: 'p', path: 'x.md', kind: 'file', test_tag: $tag}"
    for first, second in ((a1, a2), (a2, a1)):  # two locations, owners attached in opposite orders
        _create(
            rig,
            "MATCH (f:WorkArtifact {artifact_uuid: $f}), (s:WorkArtifact {artifact_uuid: $s}) "
            f"CREATE (l:ArtifactLocation {fields}) CREATE (f)-[:HAS_LOCATION]->(l) CREATE (s)-[:HAS_LOCATION]->(l)",
            f=first, s=second,
        )
    rows = rig.repo.execute(
        f"MATCH (n:ArtifactLocation) WHERE n.test_tag = $tag RETURN {identity_cypher('n')} AS identity",
        params={"tag": rig.tag},
    )
    identities = [str(r["identity"]) for r in rows]
    assert len(identities) == 2 and identities[0] == identities[1]
    assert identities[0].startswith(f"ArtifactLocation|{a1}"), "the smallest owner key is used"


def test_the_checked_turn_purge_returns_the_number_of_turns_it_deleted(rig: _Rig) -> None:
    _seed(rig)
    for i in range(2):
        _create(rig, "CREATE (:TurnEvidence {turn_id: $u, namespace: $ns, test_tag: $tag})", u=f"{rig.tag}-x{i}")
    members = _list(rig)
    removed = rig.adapter.purge_turn_evidence(rig.ns, attempt=_attempt(rig, members))
    assert removed == 3
    assert not [i for i in _identities(rig) if i.startswith("TurnEvidence|")]
