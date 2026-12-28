"""Offline tests for the namespace erase member list and its enforcement (ADR 0028 decision 6).

The fake store is statement-level (it cannot evaluate Cypher): it answers the selection statements
with scripted identity rows and plays the delete's in-statement gate from a script, so these tests
cover the Python half (hashing, the check, the rounds, the operation id, the Falkor delete by
identity) and the statement text. The Cypher itself is exercised by the online tests.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from menhir.infrastructure.erasure_attempt_guard import ErasureAttempt
from menhir.infrastructure.erasure_subjects import CLOSURE_SUBJECT_TYPES
from menhir.infrastructure.namespace_erase_members import (
    UNIDENTIFIED,
    ErasureMembersChangedError,
    ErasureUnlistedMembersError,
    NamespaceMembers,
    build_members,
    check_rows,
    expected_params,
    gate_cypher,
    identity_cypher,
    member_hash,
    read_marker_identities,
    watermark_identity,
)
from menhir.infrastructure.namespace_erase_member_listing import list_namespace_members
from menhir.infrastructure.memory_queries_namespace_erase import doomed_members_select_cypher
from menhir.infrastructure.turn_evidence_repository_purge import list_turn_purge_members
from tests.test_erasure_attempt_guard import OP, _CallSiteStore, _list_op

_HASH = re.compile(r"^[A-Za-z]+\|[0-9a-f]{64}$")
_RAW_PATH = "C:/secret/project/notes.md"
_RAW_NS = "private-namespace-text"


def _members(*identities: str, namespaces: tuple[str, ...] = ("ns",), turns: tuple[str, ...] = ()) -> NamespaceMembers:
    return build_members(
        [{"identity": i, "uuid": None} for i in identities], namespaces, turns,
    )


def _attempt(members: NamespaceMembers | None) -> ErasureAttempt:
    return ErasureAttempt(op_id=OP, attempt_id="A", sealed=True, members=members)


def _row(identity: str | None, op: str | None = None) -> dict[str, Any]:
    return {"identity": identity, "uuid": None, "op": op}


class _MemberStore(_CallSiteStore):
    """Scripted selection rows and a scripted in-statement gate (``True`` = the gate opens)."""

    def __init__(self, rows: list[dict[str, Any]], namespaces: list[str] | None = None) -> None:
        super().__init__("ns")
        self.rows = rows
        self.namespaces = namespaces if namespaces is not None else ["ns"]
        self.doomed_ids: list[str] = []
        self.gate_script: list[bool] = []
        self.selects = 0
        self.deletes: list[dict[str, Any]] = []
        self.delete_queries: list[str] = []

    def _dispatch(self, query: str, params: dict[str, Any]) -> list[dict]:
        if "RETURN member_rows" in query:
            self.selects += 1
            return [{"member_rows": list(self.rows), "namespaces": list(self.namespaces),
                     "doomed_ids": list(self.doomed_ids)}]
        if "expected_identities" in params:
            self.deletes.append(params)
            self.delete_queries.append(query)
            self.graph_writes += 1
            opens = self.gate_script.pop(0) if self.gate_script else True
            if not opens:
                return []
            return [{"deleted": 1, "c": 1, "watermarks_reset": 0, "repairs": []}]
        return super()._dispatch(query, params)


class _FalkorMemberStore(_MemberStore):
    cypher_engine = "falkor"


def _namespace_delete(store: _MemberStore, attempt: ErasureAttempt | None) -> Any:
    from menhir.infrastructure.memory_queries import MemoryQueryRepository

    return MemoryQueryRepository(store).delete_namespace_with_scalar_cascade(
        "gid", "ns", operation_id=f"{OP}:x", attempt=attempt
    )


def _neo4j_purge(store: _MemberStore, attempt: ErasureAttempt | None) -> Any:
    from menhir.infrastructure.turn_evidence_repository import TurnEvidenceRepository

    return TurnEvidenceRepository(store).purge_namespace("ns", attempt=attempt)


# ---------------------------------------------------------------------------------------------
# M1 / M2: identity table, hashing, listing (T8)
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "fragment",
    [
        "n.uuid", "TurnEvidence", "n.turn_id", "n.turn_key", "assertion_key", "source_key",
        "assertion_id", "repair_key", "rebind_key", "marker_key", "artifact_uuid", "source_uuid",
        "question_uuid", "declaration_uuid", "intent_key", "CountingFlagState", "TodoLocation", "ArtifactLocation", "Watermarks|",
        "ConsolidationWatermark", "ScalarConsolidationWatermark", "EventConsolidationWatermark",
        "CountingConsolidationWatermark", "ELSE null END",
    ],
)
def test_identity_table_names_every_label_and_key(fragment: str) -> None:
    assert fragment in identity_cypher("n").replace("dn", "n")


def test_member_hash_is_kind_and_sha256_only() -> None:
    hashed = member_hash(f"TodoLocation|1|{_RAW_PATH}")
    assert _HASH.match(hashed) and hashed.startswith("TodoLocation|")
    assert _RAW_PATH not in hashed


def test_build_members_never_keeps_raw_keys_or_namespaces() -> None:
    members = build_members(
        [_row(f"TodoLocation|{_RAW_PATH}"), _row("uuid|abc"), _row(None)],
        [_RAW_NS], ["turn-raw-id"], extra_namespaces=["gid-raw"],
    )
    assert members.unidentified == 1
    assert members.graph_members and all(_HASH.match(h) for h in members.graph_members)
    blob = " ".join(members.graph_members)
    for raw in (_RAW_PATH, _RAW_NS, "turn-raw-id", "gid-raw"):
        assert raw not in blob
    # fixed members: the erased namespaces' watermarks and both read markers of the listed turn
    assert member_hash(watermark_identity(_RAW_NS)) in members.graph_members
    for identity in read_marker_identities(["turn-raw-id"]):
        assert member_hash(identity) in members.graph_members


def test_default_namespace_spellings_share_one_watermark_identity() -> None:
    assert watermark_identity("") == watermark_identity("\u0000null") == watermark_identity("::nul::null") == watermark_identity("default")


def test_exceptions_carry_counts_only() -> None:
    members = _members("uuid|a")
    with pytest.raises(ErasureUnlistedMembersError) as caught:
        check_rows(members, [_row(f"TodoLocation|{_RAW_PATH}"), _row(None)], ["ns"], OP)
    assert (caught.value.unlisted, caught.value.unidentified) == (1, 1)
    assert _RAW_PATH not in str(caught.value) and "TodoLocation" not in str(caught.value)
    assert str(ErasureMembersChangedError("changed")) == "changed"


# ---------------------------------------------------------------------------------------------
# M5b: the Python check
# ---------------------------------------------------------------------------------------------
def test_check_passes_for_listed_rows_and_namespaces() -> None:
    check_rows(_members("uuid|a", "TurnEvidence|t1"), [_row("uuid|a"), _row("TurnEvidence|t1")], ["ns"], OP)


def test_check_refuses_an_unlisted_row_and_an_unlisted_reset_namespace() -> None:
    members = _members("uuid|a")
    with pytest.raises(ErasureUnlistedMembersError) as row_error:
        check_rows(members, [_row("uuid|a"), _row("uuid|new")], ["ns"], OP)
    assert (row_error.value.unlisted, row_error.value.unidentified) == (1, 0)
    with pytest.raises(ErasureUnlistedMembersError) as ns_error:
        check_rows(members, [_row("uuid|a")], ["ns", "dependent-view-ns"], OP)
    assert ns_error.value.unlisted == 1


def test_check_refuses_a_node_without_identity() -> None:
    with pytest.raises(ErasureUnlistedMembersError) as caught:
        check_rows(_members("uuid|a"), [_row("uuid|a"), _row(None)], ["ns"], OP)
    assert (caught.value.unlisted, caught.value.unidentified) == (0, 1)


def test_repair_rows_of_this_operation_are_listed_and_another_operations_are_not() -> None:
    members = _members("uuid|a")
    check_rows(members, [_row("ScalarProjectionRepair|k", op=f"{OP}:abc")], ["ns"], OP)
    with pytest.raises(ErasureUnlistedMembersError):
        check_rows(members, [_row("ScalarProjectionRepair|k", op="other-op:abc")], ["ns"], OP)
    with pytest.raises(ErasureUnlistedMembersError):
        check_rows(members, [_row("ScalarProjectionRepair|k", op=OP)], ["ns"], OP)  # no ':' suffix


def test_a_watermark_created_after_listing_does_not_block() -> None:
    """Watermarks and read markers are listed by identity up front, whether or not they exist."""
    members = build_members([_row("TurnEvidence|t1")], ["ns"], ["t1"])
    check_rows(members, [_row("TurnEvidence|t1"), _row("Watermarks|ns"), _row("TypedReadMarker|scalar:t1")],
               ["ns"], OP)


def test_expected_params_passes_the_engines_order_through_unsorted() -> None:
    params = expected_params([_row("b"), _row("a")], ["z", "a"])
    assert params == {"expected_identities": ["b", "a"], "expected_namespaces": ["z", "a"]}


def test_selections_and_gate_share_one_ordered_distinct_namespace_block() -> None:
    from menhir.infrastructure.memory_queries_namespace_erase import doomed_members_select_cypher
    from menhir.infrastructure.namespace_erase_members import reset_namespaces_cypher
    from menhir.infrastructure.turn_evidence_repository_purge import purge_members_select_cypher

    block = reset_namespaces_cypher("namespaces", "namespaces")
    assert "WITH DISTINCT ns" in block and "ORDER BY ns" in block
    assert block in purge_members_select_cypher()
    assert "WITH DISTINCT ns\n                ORDER BY ns" in doomed_members_select_cypher(False)
    assert "WITH DISTINCT ns\n                ORDER BY ns" in doomed_members_select_cypher(True)


# ---------------------------------------------------------------------------------------------
# M5c: statement text
# ---------------------------------------------------------------------------------------------
def test_gate_is_list_equality_not_membership() -> None:
    text = gate_cypher("doomed", "doomed", "namespaces", "namespaces", "f, doomed, namespaces")
    assert "= $expected_identities" in text and "= $expected_namespaces" in text
    assert re.search(r"\bIN \$(members|expected)", text) is None
    assert UNIDENTIFIED in text  # a NULL identity can never equal an expected entry


def test_namespace_delete_gate_sits_before_the_repair_foreach_and_every_write() -> None:
    store = _MemberStore([_row("uuid|a")])
    _list_op(store, "ns", attempt="A")
    _namespace_delete(store, _attempt(_members("uuid|a")))
    query = store.delete_queries[0]
    gate = query.index("= $expected_identities")
    assert gate < query.index("MERGE (rr:ScalarProjectionRepair")
    assert gate < query.index("SET v.episode_uuids")
    assert gate < query.index("DETACH DELETE")
    assert query.index("MERGE (f:EvidenceNamespaceFence") < gate  # only the fence bump precedes it


def test_the_purge_gate_sits_before_every_write_but_the_fence_bump() -> None:
    store = _MemberStore([_row("TurnEvidence|t1")])
    _list_op(store, "ns", attempt="A")
    _neo4j_purge(store, _attempt(_members("TurnEvidence|t1")))
    query = store.delete_queries[0]
    gate = query.index("= $expected_identities")
    assert gate < query.index("FOREACH (v IN dependent_views")
    assert gate < query.index("DETACH DELETE")


def test_listing_and_deletes_share_the_selection_text() -> None:
    from menhir.infrastructure.memory_queries_namespace_erase import (
        doomed_members_select_cypher,
        doomed_selection_cypher,
    )
    from menhir.infrastructure.turn_evidence_repository_purge import (
        purge_members_select_cypher,
        purge_selection_cypher,
    )

    for native in (False, True):
        assert doomed_selection_cypher(native).replace("f, repairs, ", "") == doomed_selection_cypher(native, "")
        assert doomed_selection_cypher(native, "") in doomed_members_select_cypher(native)
    assert purge_selection_cypher().replace("f, ", "").replace("f.namespace_key", "$namespace_key") \
        == purge_selection_cypher("", "$namespace_key")
    assert purge_selection_cypher("", "$namespace_key") in purge_members_select_cypher()


#: Lists that reach a statement without an ``AS`` the check could follow (used by the text cases below).
_LIST_NAMES = ("repairs", "direct", "subs", "doomed", "dependent_views", "dependent_namespaces", "owners")
_AGGREGATE = re.compile(r"\b(?:collect|count|sum|min|max|avg|stdev|percentileCont|percentileDisc)\(")
_CLAUSE = re.compile(
    r"\b(?:WITH|RETURN|CALL|MATCH|OPTIONAL|UNWIND|WHERE|FOREACH|ORDER|SET|MERGE|DETACH)\b"
)


def _stages_grouped_by_a_list(query: str) -> list[str]:
    """Every ``WITH``/``RETURN`` that aggregates, or is ``DISTINCT``, with a node list as a key.

    List names are followed through the statement: whatever a stage names from a ``collect``, a
    list literal, a list function or another list is a list in later stages.
    """
    text = " ".join(query.split())
    found = []
    names = set(_LIST_NAMES)

    def is_list(item: str) -> bool:
        return re.match(rf"(?:(?:{'|'.join(sorted(names))})\b|\[|(?:tail|reverse)\()", item) is not None

    for start in re.finditer(r"(?<!STARTS )(?<!ENDS )\b(?:WITH|RETURN)\b", text):
        items, depth, begin, pos = [], 0, start.end(), start.end()
        while pos < len(text):
            char = text[pos]
            if depth == 0 and (char in ")]}" or _CLAUSE.match(text, pos)):
                break
            depth += (char in "([{") - (char in ")]}")
            if char == "," and depth == 0:
                items.append(text[begin:pos].strip())
                begin = pos + 1
            pos += 1
        items.append(text[begin:pos].strip())
        groups = items[0].startswith("DISTINCT ") or any(_AGGREGATE.search(item) for item in items)
        items[0] = items[0].removeprefix("DISTINCT ")
        if groups and any(is_list(item) for item in items):
            found.append(text[start.start():pos])
        for item in items:
            alias = re.search(r" AS (\w+)$", item)
            if alias and (is_list(item) or item.startswith("collect(")):
                names.add(alias[1])
    return found


def test_falkor_namespace_erase_never_groups_by_a_node_list() -> None:
    """FalkorDB hashes a list used as a grouping key once per row, so such a stage is quadratic."""
    from menhir.infrastructure.falkor_backend.schema_namespaces import SchemaNamespaceMixin
    from tests.infrastructure.test_pattern_comprehension_lambda_guard import _RecordingFalkor

    plain: Any = _RecordingFalkor()
    _namespace_delete(plain, None)
    checked = _FalkorMemberStore([_row("uuid|a")])
    _list_op(checked, "ns", attempt="A")
    _namespace_delete(checked, _attempt(_members("uuid|a")))
    assert plain.queries and checked.delete_queries
    for query in (
        *plain.queries, *checked.delete_queries, doomed_members_select_cypher(True),
        SchemaNamespaceMixin._namespace_doomed_prefix(),
    ):
        assert _stages_grouped_by_a_list(query) == []


@pytest.mark.parametrize("stage", [
    "WITH doomed, collect(v) AS vs",
    "WITH direct, d, s, collect(DISTINCT o) AS owners",
    "CALL { WITH doomed RETURN doomed AS d2, collect(1) AS c }",
    "WITH doomed AS dl, collect(v) AS vs",
    "WITH doomed, count(v) AS vc, collect(v) AS vs",
    "WITH DISTINCT doomed, v",
    "WITH dependent_namespaces, collect(v) AS vs",
    "WITH v, collect(v) AS mine WITH mine, v, count(v) AS c",
    "WITH doomed AS other WITH other, collect(v) AS vs",
    "WITH doomed, size(collect(v)) AS c",
    "WITH doomed, avg(v.n) AS a",
    "WITH tail(doomed) AS rest, collect(v) AS vs",
])
def test_the_grouping_check_sees_each_form(stage: str) -> None:
    assert len(_stages_grouped_by_a_list(f"MATCH (v) {stage} RETURN 1 AS one")) == 1


# ---------------------------------------------------------------------------------------------
# M5: both deletes, Neo4j-shaped (T2, T3, T4, T5)
# ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("call", [_namespace_delete, _neo4j_purge], ids=["namespace-delete", "turn-purge"])
@pytest.mark.parametrize("store_cls", [_MemberStore, _FalkorMemberStore], ids=["neo4j", "falkor"])
def test_listed_doomed_set_runs_the_delete_with_the_expected_lists(call: Any, store_cls: Any) -> None:
    if call is _neo4j_purge and store_cls is _FalkorMemberStore:
        pytest.skip("the Falkor turn purge has its own body; see the Falkor tests below")
    store = store_cls([_row("uuid|b"), _row("uuid|a")], ["ns", "view-ns"])
    _list_op(store, "ns", attempt="A")
    members = build_members([_row("uuid|a"), _row("uuid|b")], ["ns", "view-ns"])
    call(store, _attempt(members))
    assert store.selects == 1 and len(store.deletes) == 1
    assert store.deletes[0]["expected_identities"] == ["uuid|b", "uuid|a"]
    assert store.deletes[0]["expected_namespaces"] == ["ns", "view-ns"]


@pytest.mark.parametrize("call", [_namespace_delete, _neo4j_purge], ids=["namespace-delete", "turn-purge"])
@pytest.mark.parametrize("rows", [
    [_row("uuid|a"), _row("uuid|new")],
    [_row("uuid|a"), _row(None)],
], ids=["unlisted-node", "no-identity"])
def test_unlisted_or_unidentified_node_removes_nothing_and_raises(call: Any, rows: list[dict]) -> None:
    store = _MemberStore(rows)
    _list_op(store, "ns", attempt="A")
    with pytest.raises(ErasureUnlistedMembersError):
        call(store, _attempt(_members("uuid|a")))
    assert store.deletes == [], "the delete statement must not run"
    assert store.rolled_back


@pytest.mark.parametrize("call", [_namespace_delete, _neo4j_purge], ids=["namespace-delete", "turn-purge"])
def test_without_members_the_statement_and_parameters_are_unchanged(call: Any) -> None:
    store = _MemberStore([_row("uuid|a")])
    _list_op(store, "ns", attempt="A")
    call(store, _attempt(None))
    assert store.selects == 0
    writes = [(q, p) for q, p in store.calls if "DETACH DELETE" in q]
    assert writes, "the delete ran"
    for query, params in writes:
        assert "expected_identities" not in query and "expected_" not in " ".join(params)
        assert "members" not in " ".join(params)


def test_a_crash_between_the_deletes_a_new_attempt_with_the_original_list_succeeds() -> None:
    """T4: the first attempt deleted part; the retry sees fewer nodes, all still on the list."""
    members = _members("uuid|a", "uuid|b", "ScalarProjectionRepair|k")
    store = _MemberStore([_row("uuid|b")])  # uuid|a is already gone
    _list_op(store, "ns", attempt="A")
    _namespace_delete(store, _attempt(members))
    assert len(store.deletes) == 1
    # the first attempt's own repair row (op id carries op_id) is listed; another operation's is not
    store.rows = [_row("uuid|b"), _row("ViewProjectionRepair|r", op=f"{OP}:earlier")]
    _namespace_delete(store, _attempt(members))
    store.rows = [_row("uuid|b"), _row("ViewProjectionRepair|r", op="someone-else:1")]
    with pytest.raises(ErasureUnlistedMembersError):
        _namespace_delete(store, _attempt(members))


@pytest.mark.parametrize("call", [_namespace_delete, _neo4j_purge], ids=["namespace-delete", "turn-purge"])
def test_a_closed_gate_restarts_the_round_and_a_later_open_gate_deletes(call: Any) -> None:
    store = _MemberStore([_row("uuid|a")])
    _list_op(store, "ns", attempt="A")
    store.gate_script = [False, True]
    call(store, _attempt(_members("uuid|a")))
    assert store.selects == 2 and len(store.deletes) == 2


@pytest.mark.parametrize("call", [_namespace_delete, _neo4j_purge], ids=["namespace-delete", "turn-purge"])
def test_three_changing_rounds_raise_members_changed(call: Any) -> None:
    store = _MemberStore([_row("uuid|a")])
    _list_op(store, "ns", attempt="A")
    store.gate_script = [False, False, False, False]
    with pytest.raises(ErasureMembersChangedError):
        call(store, _attempt(_members("uuid|a")))
    assert len(store.deletes) == 3
    assert store.rolled_back


def test_a_node_added_between_check_and_statement_is_refused_the_next_round() -> None:
    """T5 (offline form): round 1's gate closes; round 2 selects the new node and refuses it."""
    store = _MemberStore([_row("uuid|a")])
    _list_op(store, "ns", attempt="A")
    store.gate_script = [False]
    original = store._dispatch

    def dispatch(query: str, params: dict[str, Any]) -> list[dict]:
        out = original(query, params)
        if "expected_identities" in params and not out:
            store.rows = [_row("uuid|a"), _row("uuid|added-meanwhile")]
        return out

    store._dispatch = dispatch  # type: ignore[method-assign]
    with pytest.raises(ErasureUnlistedMembersError):
        _namespace_delete(store, _attempt(_members("uuid|a")))
    assert len(store.deletes) == 1


# ---------------------------------------------------------------------------------------------
# M4: operation ids
# ---------------------------------------------------------------------------------------------
def test_operation_ids_carry_the_op_id_only_with_an_attempt() -> None:
    store = _MemberStore([])
    _list_op(store, "ns", attempt="A")
    _neo4j_purge(store, _attempt(None))
    with_attempt = [p["operation_id"] for q, p in store.calls if "operation_id" in p and "DETACH DELETE" in q]
    assert with_attempt and all(v.startswith(f"{OP}:") for v in with_attempt)
    plain = _MemberStore([])
    _neo4j_purge(plain, None)
    without = [p["operation_id"] for q, p in plain.calls if "operation_id" in p and "DETACH DELETE" in q]
    assert without and all(":" not in v for v in without)


def test_adapter_delete_namespace_ids_follow_the_attempt() -> None:
    from menhir.infrastructure.memory_graph_adapter_memory_queries import MemoryQueryMixin

    seen: list[str] = []

    class _Queries:
        def delete_namespace_with_scalar_cascade(self, group_id, ns, *, operation_id, **kw):
            seen.append(operation_id)
            return {"deleted": 0}

    class _Scalar:
        def repair_pending_deletions(self, **kw):
            return {"failed": []}

    class _Adapter(MemoryQueryMixin):
        _memory_queries = _Queries()

        def scalar_state_service(self):
            return _Scalar()

    _Adapter().delete_namespace("g", attempt=_attempt(None))
    _Adapter().delete_namespace("g")
    assert seen[0].startswith(f"{OP}:") and ":" not in seen[1]


# ---------------------------------------------------------------------------------------------
# M2: the listing
# ---------------------------------------------------------------------------------------------
def test_list_namespace_members_merges_both_deletes_and_adds_the_fixed_members() -> None:
    store = _MemberStore([_row("uuid|a", None), _row(None)], ["ns", "view-ns"])
    store.doomed_ids = ["t1"]
    members = list_namespace_members(store, "gid", "ns", list_turn_purge_members, doomed_members_select_cypher)
    assert members.unidentified >= 1
    for identity in ("Watermarks|ns", "Watermarks|view-ns", "Watermarks|gid",
                     "TypedReadMarker|scalar:t1", "TypedReadMarker|event:t1", "uuid|a",
                     "CountingFlagState|ns", "CountingFlagState|gid"):
        assert member_hash(identity) in members.graph_members, identity
    assert all(_HASH.match(h) for h in members.graph_members)


def test_capture_namespace_members_exists_on_the_protocol_and_both_backends() -> None:
    from menhir.infrastructure.falkor_backend.schema_namespaces import SchemaNamespaceMixin
    from menhir.infrastructure.graph_backend import GraphBackend
    from menhir.infrastructure.memory_graph_adapter_memory_queries import MemoryQueryMixin
    from menhir.infrastructure.neo4j_backend.backend_reads import BackendReadsMixin

    for cls in (GraphBackend, MemoryQueryMixin, SchemaNamespaceMixin, BackendReadsMixin):
        assert hasattr(cls, "capture_namespace_members"), cls


# ---------------------------------------------------------------------------------------------
# M5 on Falkor: select everything, check, then delete only the selected nodes
# ---------------------------------------------------------------------------------------------
class _FalkorPurgeStore(_FalkorMemberStore):
    """Answers the Falkor purge body's reads with one scripted turn."""

    def __init__(self, identity: str | None, listed_turn: bool = True) -> None:
        super().__init__([])
        self.turn_identity = identity
        self.listed_turn = listed_turn
        self.statements: list[tuple[str, dict[str, Any]]] = []

    def _dispatch(self, query: str, params: dict[str, Any]) -> list[dict]:
        self.statements.append((query, params))
        if "RETURN id(t) AS tid" in query:
            return [{"tid": 7, "turn_id": "t1"}]
        if "MATCH (n:TurnEvidence) WHERE id(n) IN $ids" in query:
            return [{"id": 7, "identity": self.turn_identity, "uuid": None, "op": None}]
        if "UNWIND $rows AS r" in query and "DETACH DELETE" in query:
            return [{"deleted": len(params["rows"])}]
        return super()._dispatch(query, params)

    def deleted(self) -> list[str]:
        return [q for q, _ in self.statements if "DETACH DELETE" in q]


def _falkor_purge(store: _FalkorPurgeStore, attempt: ErasureAttempt) -> Any:
    from menhir.infrastructure.falkor_backend.turn_evidence import FalkorTurnEvidenceRepository

    return FalkorTurnEvidenceRepository(store).purge_namespace("ns", attempt=attempt)


def test_falkor_purge_deletes_only_the_checked_nodes_by_id_and_identity() -> None:
    store = _FalkorPurgeStore("TurnEvidence|t1")
    _list_op(store, "ns", attempt="A")
    members = build_members([_row("TurnEvidence|t1")], ["ns"], ["t1"])
    assert _falkor_purge(store, _attempt(members)) == 1
    by_identity = [(q, p) for q, p in store.statements if "UNWIND $rows AS r" in q]
    assert len(by_identity) == 1
    query, params = by_identity[0]
    assert "id(n) = r.id" in query and "WHERE identity = expected" in query and "n:TurnEvidence" in query
    assert params["rows"] == [{"id": 7, "identity": "TurnEvidence|t1"}]
    # no statement deletes by a bare id list once a member list is given
    assert not [q for q in store.deleted() if "IN $tids" in q or "IN $aids" in q]


@pytest.mark.parametrize("identity", ["TurnEvidence|someone-elses", None], ids=["unlisted", "no-identity"])
def test_falkor_purge_refuses_before_any_write_but_the_fence_bump(identity: str | None) -> None:
    store = _FalkorPurgeStore(identity)
    _list_op(store, "ns", attempt="A")
    members = build_members([_row("TurnEvidence|t1")], ["ns"], ["t1"])
    with pytest.raises(ErasureUnlistedMembersError):
        _falkor_purge(store, _attempt(members))
    assert store.deleted() == []
    writes = [q for q, _ in store.statements if "SET v." in q or "MERGE (rr:" in q or "UNWIND $rows" in q]
    assert writes == []
    assert any("MERGE (f:EvidenceNamespaceFence" in q for q, _ in store.statements)


@pytest.mark.parametrize("label", ["TurnEvidence", "AssertionRebind"])
def test_falkor_probe_returns_an_operation_id_only_for_projection_repairs(label: str) -> None:
    from menhir.infrastructure.falkor_backend._turn_evidence_cypher_purge import _probe_identities

    store = _FalkorPurgeStore("x")
    _probe_identities(store, label, [1])
    assert "null AS op" in store.statements[-1][0]
    _probe_identities(store, "ScalarProjectionRepair", [1])
    assert "n.operation_id AS op" in store.statements[-1][0]


@pytest.mark.parametrize("label", ["TurnEvidence", "AssertionRebind"])
def test_falkor_check_ignores_an_own_operation_prefix_on_other_labels(label: str) -> None:
    from menhir.infrastructure.falkor_backend import _turn_evidence_cypher_purge as module

    store = _FalkorPurgeStore("x")
    members = build_members([_row("uuid|a")], ["ns"])
    by_label = {label: [{"id": 1, "identity": f"{label}|unlisted", "op": f"{OP}:x"}]}
    original = module._select_purge_members
    module._select_purge_members = lambda *a, **k: (by_label, ["ns"])
    try:
        with pytest.raises(ErasureUnlistedMembersError):
            module._check_selected(store, _attempt(members), "ns", "op", {}, {})
    finally:
        module._select_purge_members = original


def test_falkor_purge_without_members_keeps_the_bare_id_deletes() -> None:
    store = _FalkorPurgeStore("TurnEvidence|t1")
    _list_op(store, "ns", attempt="A")
    _falkor_purge(store, _attempt(None))
    assert any("IN $tids" in q for q in store.deleted())
    assert not [q for q, _ in store.statements if "UNWIND $rows AS r" in q]


def _delete_digest(store: Any, start: int) -> str:
    """Hash of EVERY statement the delete sent after ``start``: whitespace-collapsed text + parameter names."""
    import hashlib

    parts = [" ".join(q.split()) + "|" + ",".join(sorted(p)) for q, p in store.calls[start:]]
    assert any("DETACH DELETE" in part for part in parts), "the delete ran"
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _pinned_digest(case: str) -> str:
    if case == "neo4j/namespace-delete":
        store: Any = _MemberStore([_row("uuid|a")])
        call: Any = _namespace_delete
    elif case == "falkor/namespace-delete":
        store = _FalkorMemberStore([_row("uuid|a")])
        call = _namespace_delete
    elif case == "neo4j/turn-purge":
        store = _MemberStore([_row("uuid|a")])
        call = _neo4j_purge
    else:
        store = _FalkorPurgeStore("TurnEvidence|t1")
        call = _falkor_purge
    _list_op(store, "ns", attempt="A")
    start = len(store.calls)
    call(store, _attempt(None))
    return _delete_digest(store, start)


class _CountingFalkorPurgeStore(_FalkorPurgeStore):
    """Answers the checked delete by identity with a scripted number of deleted nodes."""

    def __init__(self, deleted: int | None) -> None:
        super().__init__("TurnEvidence|t1")
        self.scripted = deleted

    def _dispatch(self, query: str, params: dict[str, Any]) -> list[dict]:
        if "UNWIND $rows AS r" in query and "DETACH DELETE" in query:
            self.statements.append((query, params))
            return [] if self.scripted is None else [{"deleted": self.scripted}]
        return super()._dispatch(query, params)


def test_falkor_checked_purge_returns_the_turns_it_deleted_not_the_ones_it_selected() -> None:
    store = _CountingFalkorPurgeStore(5)  # selects ONE turn
    _list_op(store, "ns", attempt="A")
    members = build_members([_row("TurnEvidence|t1")], ["ns"], ["t1"])
    assert _falkor_purge(store, _attempt(members)) == 5


@pytest.mark.parametrize("scripted", [0, None])
def test_falkor_checked_purge_fails_when_it_deleted_fewer_turns_than_it_selected(
    scripted: int | None,
) -> None:
    store = _CountingFalkorPurgeStore(scripted)
    _list_op(store, "ns", attempt="A")
    members = build_members([_row("TurnEvidence|t1")], ["ns"], ["t1"])
    with pytest.raises(ErasureMembersChangedError):
        _falkor_purge(store, _attempt(members))


def test_falkor_delete_by_identity_counts_ids_before_it_deletes() -> None:
    from menhir.infrastructure.falkor_backend._turn_evidence_cypher_purge import _delete_selected

    store = _CountingFalkorPurgeStore(2)
    assert _delete_selected(store, "TurnEvidence", [{"id": 1, "identity": "a"}, {"id": 2, "identity": "b"}]) == 2
    query = " ".join(store.statements[-1][0].split())
    assert "collect(id(n)) AS doomed_ids" in query and "count(n)" not in query
    assert query.index("collect(id(n))") < query.index("DETACH DELETE")
    assert _delete_selected(store, "TurnEvidence", []) == 0


def test_a_blank_key_is_missing_for_uuid_and_every_keyed_label_except_the_counting_flag() -> None:
    from menhir.infrastructure import namespace_erase_members as module

    text = " ".join(identity_cypher("n").split())
    assert module.blank_text_cypher("n.uuid") in text
    # tab, LF and CR count as blank on FalkorDB too, whose trim() strips spaces only
    assert "'\\t', ' '" in text and "'\\n', ' '" in text and "'\\r', ' '" in text
    for label, props in module._KEYED_LABELS:
        for prop in props:
            blank_aware = module.blank_text_cypher(f"n.{prop}") in text
            assert blank_aware == (label not in module._RAW_KEY_LABELS), (label, prop)
    # the counting flag keeps the key as written (a blank namespace can have a flag state)
    assert "WHEN n:CountingFlagState AND toString(n.namespace_key) IS NOT NULL" in text
    # watermarks keep their own rule
    assert "IN ['', '\\u0000null', '::nul::null']" in text


def test_a_blank_turn_id_falls_through_to_the_turn_key_in_the_text() -> None:
    text = " ".join(identity_cypher("n").split())
    from menhir.infrastructure.namespace_erase_members import blank_text_cypher as blank

    id_part = f"CASE WHEN n.turn_id IS NULL OR {blank('n.turn_id')} THEN null ELSE toString(n.turn_id) END"
    key_part = f"CASE WHEN n.turn_key IS NULL OR {blank('n.turn_key')} THEN null ELSE toString(n.turn_key) END"
    assert f"coalesce({id_part}, {key_part})" in text


def test_the_identity_keeps_the_raw_text_and_does_not_trim_it() -> None:
    text = " ".join(identity_cypher("n").split())
    assert "ELSE toString(n.uuid) END" in text
    assert "THEN 'uuid|' + CASE" in text and "THEN trim(" not in text


def test_the_location_owner_is_the_smallest_non_blank_key_and_is_rendered_once() -> None:
    from menhir.infrastructure import namespace_erase_members as module

    text = " ".join(identity_cypher("n").split())
    assert "head(" not in text
    owner = module._location_owner("n")
    assert owner.startswith("reduce(own_min = null, own_k IN [(o)-[:HAS_LOCATION]->(n) |")
    assert "own_k < own_min" in owner and module.blank_text_cypher("o.uuid") in owner
    assert module._location_key("n").startswith(owner)
    assert text.count(owner) == 4  # the TodoLocation and ArtifactLocation WHEN and key, from one function


def test_the_listing_sends_the_parameters_the_namespace_delete_sends_for_a_blank_namespace() -> None:
    store = _MemberStore([_row("uuid|a")])
    list_namespace_members(store, "g", "", list_turn_purge_members, doomed_members_select_cypher)
    listed = next(p for q, p in store.calls if "RETURN member_rows" in q or "member_rows" in q)
    deleter = _MemberStore([_row("uuid|a")])
    _list_op(deleter, "g", attempt="A")
    from menhir.infrastructure.memory_queries import MemoryQueryRepository

    MemoryQueryRepository(deleter).delete_namespace_with_scalar_cascade(
        "g", "", operation_id=f"{OP}:x", attempt=_attempt(None)
    )
    sent = next(p for q, p in deleter.calls if "DETACH DELETE" in q)
    for key in ("group_id", "namespace", "namespace_key"):
        assert listed[key] == sent[key], key


# Pinned from HEAD 8c409f71 (the branch before the member-list fixes); change only on purpose.
# Re-pinned for #901: the erase now selects Views anchored on erased assertions and blanks every dependent View.
# Re-pinned for #895: the namespace delete also removes check notes, evidence, rebinds and read markers.
# Re-pinned for #1656: a surviving namespace keeps the counts it still has to rebuild.
# Re-pinned for #1787: the reset also matches the FalkorDB key of messages with no namespace.
# Re-pinned for the FalkorDB 512-byte text join fix: the repair key uses string.join on FalkorDB.
_PINNED_DELETE_DIGESTS = {
    "neo4j/namespace-delete": "c6f4651b8fd79ec078c81d0351874ff520a432e476c001c1eab188e99ee89e93",
    "falkor/namespace-delete": "ece479ca86dc31927d875817a285500c686e93b46afc6668afb9305c23d2527a",
    "neo4j/turn-purge": "0c5a17f86f07d481bc7006559053189a5cd1815254bb0493acf6d6cd567a196a",
    "falkor/turn-purge": "51e0de232759d8d8fa780bcd0c6fdac4dc362038c04da1343b7e48f1a1cb6037",
}


@pytest.mark.parametrize("case", sorted(_PINNED_DELETE_DIGESTS))
def test_without_members_the_delete_text_and_parameter_names_are_pinned(case: str) -> None:
    assert _pinned_digest(case) == _PINNED_DELETE_DIGESTS[case]


# ---------------------------------------------------------------------------------------------
# M6: graph-member subjects never become a purge target
# ---------------------------------------------------------------------------------------------
def test_graph_member_is_not_a_closure_subject() -> None:
    assert "GRAPH_MEMBER" not in CLOSURE_SUBJECT_TYPES


# ---------------------------------------------------------------------------------------------
# The view rebuild runs after the fence opens: ids, the in-delete repair and the later one
# ---------------------------------------------------------------------------------------------
def _repair_adapter(passes: list[tuple[int, int, int]]) -> tuple[Any, list[dict[str, Any]], list[str]]:
    """An adapter whose scalar repair answers ``passes`` as (repaired, failed, examined)."""
    from menhir.infrastructure.memory_graph_adapter_memory_queries import MemoryQueryMixin

    calls: list[dict[str, Any]] = []
    ids: list[str] = []

    class _Queries:
        def delete_memory_with_scalar_cascade(self, uuid, *, operation_id, **kw):
            ids.append(operation_id)
            return {"touched": True}

        def delete_namespace_with_scalar_cascade(self, group_id, ns, *, operation_id, **kw):
            ids.append(operation_id)
            return {"deleted": 0}

    class _Scalar:
        def repair_pending_deletions(self, **kw):
            calls.append(kw)
            repaired, failed, examined = passes.pop(0) if passes else (0, 0, 0)
            return {"repaired": ["r"] * repaired, "failed": [{}] * failed, "examined": examined}

    class _Adapter(MemoryQueryMixin):
        _memory_queries = _Queries()

        def scalar_state_service(self):
            return _Scalar()

    return _Adapter(), calls, ids


def test_memory_delete_ids_carry_the_op_id_only_with_an_attempt() -> None:
    adapter, calls, ids = _repair_adapter([])
    adapter.delete_memory_detailed("m", attempt=_attempt(None))
    adapter.delete_memory_detailed("m", attempt=_attempt(None))
    assert calls == []
    adapter.delete_memory_detailed("m")

    assert ids[0].startswith(f"{OP}:") and ids[1].startswith(f"{OP}:") and ids[0] != ids[1]
    assert ":" not in ids[2]
    assert [c["operation_id"] for c in calls] == [ids[2]]


def test_deletes_do_not_repair_under_an_attempt_and_still_do_without() -> None:
    adapter, calls, ids = _repair_adapter([])
    adapter.delete_namespace("g", attempt=_attempt(None))
    assert calls == []
    adapter.delete_namespace("g")
    assert [c["operation_id"] for c in calls] == [ids[1]]


def test_erased_repair_selects_one_erase_or_every_erase_but_no_activation() -> None:
    adapter, calls, _ = _repair_adapter([])
    assert adapter.repair_erased_projections(op_id=OP) == {"repaired": 0, "failed": 0}
    adapter.repair_erased_projections()

    one, every = calls
    assert one["erase_op_id"] == OP and "operation_kinds" not in one
    assert every["operation_kinds"] == ["MEMORY_DELETE", "NAMESPACE_DELETE"]
    assert "erase_op_id" not in every
    # A namespace that is being erased is left for a later pass, whoever asks.
    assert one["skip_erasing"] is True and every["skip_erasing"] is True
    # No fixed time: a value stored during a long pass must not count as future.
    assert "as_of" not in one and "as_of" not in every


def test_erased_repair_goes_on_after_a_full_page_that_repaired_something(caplog) -> None:
    adapter, calls, _ = _repair_adapter([(199, 1, 200), (3, 1, 4)])

    assert adapter.repair_erased_projections() == {"repaired": 202, "failed": 1}
    assert len(calls) == 2
    assert "202 repaired, 1 still pending" in caplog.text


def test_erased_repair_stops_on_a_full_page_that_repaired_nothing() -> None:
    adapter, calls, _ = _repair_adapter([(0, 200, 200), (5, 0, 5)])

    assert adapter.repair_erased_projections() == {"repaired": 0, "failed": 200}
    assert len(calls) == 1


def test_erased_repair_finds_every_receipt_of_the_erase_whatever_its_suffix() -> None:
    """A replayed erase asks by op id, so receipts written by an earlier attempt are found."""
    from menhir.infrastructure.memory_graph_adapter_memory_queries import MemoryQueryMixin
    from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository

    receipts = [{"repair_key": k, "operation_id": k} for k in (f"{OP}:aaa", f"{OP}:bbb", f"{OP}x:ccc")]
    repaired: list[str] = []

    class _Store:
        def execute(self, query, params=None):
            assert "rr.operation_id STARTS WITH $erase_op_prefix" in query
            return [r for r in receipts if r["operation_id"].startswith(params["erase_op_prefix"])]

    class _Scalar:
        def repair_pending_deletions(self, *, limit, erase_op_id, skip_erasing):
            found = TypedAssertionRepository(_Store()).pending_projection_repairs(
                erase_op_id=erase_op_id, limit=limit, skip_erasing=skip_erasing)
            keys = [r["repair_key"] for r in found]
            repaired.extend(keys)
            return {"repaired": keys, "failed": [], "examined": len(found)}

    class _Adapter(MemoryQueryMixin):
        def scalar_state_service(self):
            return _Scalar()

    assert _Adapter().repair_erased_projections(op_id=OP) == {"repaired": 2, "failed": 0}
    assert repaired == [f"{OP}:aaa", f"{OP}:bbb"]
