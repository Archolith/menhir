"""After an erase no dependent View version holds any text or value (#901, ADR 0028 step 4).

The blanking write is driven by ONE keep-list in ``infrastructure.view_erase_blank``. The
classification test collects the properties the real record path writes and requires each to be
classified (kept, emptied, forced false, or explicitly dropped), so a new property fails here.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.falkor import NamespaceFenceLocks
from menhir.infrastructure.falkor_backend._turn_evidence_cypher_purge import (
    purge_namespace_falkor,
)
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.infrastructure.memory_queries_erasure import _erased_assertion_condition
from menhir.infrastructure.publish_fence import NEW_TEXT
from menhir.infrastructure.turn_evidence_repository import TurnEvidenceRepository
from menhir.infrastructure.view_erase_blank import (
    DROPPED_VIEW_PROPERTIES,
    EMPTIED_TEXT_PROPERTIES,
    blank_view_text,
    blanked_property_names,
    view_anchored_on_erased_assertion,
    view_needs_erase_work,
    view_on_erased_slot,
)
from menhir.infrastructure.view_models import ViewKind
from menhir.infrastructure.view_repository import ViewRepository

pytestmark = pytest.mark.unit


class _CaptureStore:
    """The record path's reads answer empty; the version write answers one committed row."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kwargs: Any):
        self.calls.append((query, dict(params or {})))
        if "TurnEvidence" in query and " AS k" in query:
            return [{"k": "ns"}]
        if "CREATE (n:" in query:
            return [{"uuid": "view-1", "turn_evidence_uuid_recorded": True}]
        return []


class _ExtensionKind(ViewKind):
    """A non-built-in kind writing one property no keep-list names."""

    name = "extension_probe"
    read_fields = "n.uuid AS uuid, n.view_subject AS subject"

    def key_discriminator(self, payload: dict[str, object]) -> str:
        return str(payload["slot"])

    def signature(self, payload: dict[str, object]) -> str:
        return str(payload["value"])

    def surface(self, subject: str, payload: dict[str, object]) -> tuple[str, str]:
        return f"{subject} extension", str(payload["value"])

    def write_props(
        self, subject: str, key: str, payload: dict[str, object]
    ) -> dict[str, object]:
        return {"view_value": str(payload["value"]), "extension_note": str(payload["value"])}

    def parse(self, row: dict[str, object]) -> dict[str, object]:
        return {"uuid": row.get("uuid"), "subject": row.get("subject")}


def _payload_for(kind_name: str) -> dict[str, Any]:
    payloads: dict[str, dict[str, Any]] = {
        "counter": {"counter": "lenses", "value": 3.0, "valid_at": "2026-01-01T00:00:00Z"},
        "timeline": {"entries": [{"when": "2026-01-01", "what": "replaced a lens"}]},
        "admission_audit": {
            "requested_source": "user", "effective_source": "agent", "granted": True,
            "reason": "tier check", "verdict_id": "verdict-1",
            "turn_evidence_uuid": "turn-1",
        },
        "scalar_state": {
            "attribute": "owns", "scope": "", "value_kind": "count", "unit": "",
            "value": 2, "valid_at": "2026-01-01T00:00:00Z",
        },
        "scalar_history": {
            "attribute": "owns", "scope": "", "value_kind": "count", "unit": "",
            "entries": [{
                "assertion_id": "assertion-1", "operation": "absolute", "value": 2,
                "valid_at": "2026-01-01T00:00:00Z", "episode_uuid": "ep-1",
            }],
            "history_signature": "signature-1", "operation_counts": {"absolute": 1},
            "entry_count": 1, "first_valid_at": "2026-01-01T00:00:00Z",
            "last_valid_at": "2026-01-01T00:00:00Z",
        },
    }
    if kind_name not in payloads:
        raise AssertionError(f"add a realistic payload for View kind {kind_name!r}")
    return payloads[kind_name]


def _create_map_keys(query: str) -> set[str]:
    match = re.search(r"CREATE \(n:\w+ \{(?P<body>.*?)\}\)", query, re.DOTALL)
    assert match is not None, query
    return set(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*:", match.group("body")))


def _properties_written(store: _CaptureStore) -> set[str]:
    writes = [(query, params) for query, params in store.calls if "CREATE (n:" in query]
    assert len(writes) == 1, [query[:80] for query, _ in writes]
    query, params = writes[0]
    extra = set((params.get("extra") or {}).keys())
    return (
        _create_map_keys(query)
        | extra
        | set(re.findall(r"(?:SET|REMOVE) n\.([A-Za-z_][A-Za-z0-9_]*)", query))
    )


def _blank_map_keys(fragment: str) -> set[str]:
    body = fragment[fragment.index("{") + 1:fragment.rindex("}")]
    return set(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*:", body))


@pytest.mark.parametrize("kind_name", sorted(ViewRepository.KINDS))
def test_every_property_the_record_path_writes_is_classified(kind_name: str) -> None:
    store = _CaptureStore()
    repo = ViewRepository(store)
    repo.record(
        kind_name, subject="Alice", namespace="ns", read_epoch=NEW_TEXT,
        name_embedding=[0.1, 0.2], **_payload_for(kind_name),
    )

    written = _properties_written(store)

    assert {"uuid", "name", "summary", "content", "view_key", "view_kind"} <= written
    unclassified = written - blanked_property_names() - DROPPED_VIEW_PROPERTIES
    assert unclassified == set(), (
        f"{kind_name} writes unclassified properties: {sorted(unclassified)}"
    )


def test_blanking_map_keeps_only_the_classified_properties() -> None:
    fragment = blank_view_text("v")

    assert fragment.startswith("SET v = {")
    assert {"name", "summary", "content"} <= _blank_map_keys(fragment)
    assert "name: ''" in fragment and "summary: ''" in fragment and "content: ''" in fragment
    assert "view_current: false" in fragment and "qs_current: false" in fragment
    assert (
        "view_key: CASE WHEN v.view_kind IN ['scalar_state', 'scalar_history']" in fragment
    )
    assert not (_blank_map_keys(fragment) & DROPPED_VIEW_PROPERTIES)


def test_blanking_map_leaves_no_property_a_repeat_erase_could_recount() -> None:
    """A repeat erase cannot recount a blanked View: every written key is a blanked property."""
    written = _blank_map_keys(blank_view_text("v"))
    assert {"name", "summary", "content", "view_key"} <= written
    assert written <= blanked_property_names()


def test_extension_property_is_dropped_by_the_keep_list() -> None:
    kind = _ExtensionKind()
    store = _CaptureStore()
    repo = ViewRepository(store, kinds={**ViewRepository.KINDS, kind.name: kind})
    repo.record(
        kind.name, subject="Alice", namespace="ns", read_epoch=NEW_TEXT,
        slot="probe", value="secret text",
    )

    written = _properties_written(store)
    assert "extension_note" in written
    assert "extension_note" not in blanked_property_names()
    assert "extension_note" not in _blank_map_keys(blank_view_text("v"))


class _Neo4j:
    def __init__(self, responses: list[list[dict[str, Any]]]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kwargs: Any):
        self.calls.append((query, dict(params or {})))
        return self.responses.pop(0) if self.responses else []


class _FalkorNeo4j(_Neo4j):
    """The same fake store, declared FalkorDB so the Falkor dialect renders."""

    cypher_engine = "falkor"

    def __init__(self, responses: list[list[dict[str, Any]]]) -> None:
        super().__init__(responses)
        self.fence_locks = NamespaceFenceLocks()


def _assert_receipts_before_blanking(query: str) -> None:
    blank = blank_view_text("blanked")
    assert query.count(blank) == 1
    assert "blanked IN dependent_views" in query
    assert query.index("MERGE (rr:ViewProjectionRepair") < query.index(blank)


def test_single_memory_erase_queues_receipts_before_blanking() -> None:
    neo4j = _Neo4j([[{"namespace_keys": ["project"]}], [{"memory_touched": 1}]])

    MemoryQueryRepository(neo4j).delete_memory_with_scalar_cascade(
        "evidence-1", operation_id="erase-1"
    )

    _assert_receipts_before_blanking(neo4j.calls[1][0])


@pytest.mark.parametrize("store", [_Neo4j, _FalkorNeo4j], ids=["neo4j", "falkor"])
def test_single_memory_erase_selects_views_by_edge_subject_and_slot(store: type[_Neo4j]) -> None:
    neo4j = store([[{"namespace_keys": ["project"]}], [{"memory_touched": 1}]])

    MemoryQueryRepository(neo4j).delete_memory_with_scalar_cascade(
        "evidence-1", operation_id="erase-1"
    )

    query = next(q for q, _ in neo4j.calls if "AS dependent_views" in q)
    selection = query[: query.index("AS dependent_views")]
    assert view_anchored_on_erased_assertion(
        _erased_assertion_condition("anchor", dialect=dialect_for(neo4j))
    ) in selection
    assert "OR v.view_subject_uuid = $node_uuid" in selection
    assert f"OR {view_on_erased_slot()}" in selection


def test_namespace_erase_queues_receipts_before_blanking() -> None:
    neo4j = _Neo4j([[{"deleted": 1}]])

    MemoryQueryRepository(neo4j).delete_namespace_with_scalar_cascade(
        "group", "project", operation_id="op-1"
    )

    _assert_receipts_before_blanking(neo4j.calls[0][0])


def test_turn_purge_queues_receipts_before_blanking() -> None:
    neo4j = _Neo4j([[{"c": 2}]])

    assert TurnEvidenceRepository(neo4j).purge_namespace("project") == 2

    _assert_receipts_before_blanking(neo4j.calls[0][0])


def _view_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "vid": 30, "uuid": "view-1", "view_key": "ns::alice::timeline",
        "view_kind": "timeline", "ns": "ns", "view_subtype": "legacy_timeline",
        "subject_uuid": None, "predicate": None, "domain": "",
        "is_current": True, "is_retired": False, "episode_uuids": ["turn-1"],
        "turn_evidence_uuid": None, "rem_sa": 0, "any_ea": 0, "rem_ea": 0,
    }
    row.update(overrides)
    return row


class _FalkorPurgeRepo:
    cypher_engine = "falkor"

    def __init__(self, view_rows: list[dict[str, Any]]) -> None:
        self.fence_locks = NamespaceFenceLocks()
        self._view_rows = view_rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kwargs: Any):
        self.calls.append((query, dict(params or {})))
        if "RETURN f.generation AS generation" in query:
            return [{"generation": 1}]
        if "RETURN id(t) AS tid" in query:
            return [{"tid": 10, "turn_id": "turn-1"}]
        if "RETURN DISTINCT id(a) AS aid" in query:
            return [{"aid": 20, "assertion_id": "assertion-1"}]
        if "RETURN DISTINCT id(event) AS eid" in query:
            return []
        if "RETURN id(v) AS vid" in query:
            return list(self._view_rows)
        return []


def test_falkor_turn_purge_selects_views_on_erased_assertion_edges() -> None:
    repo = _FalkorPurgeRepo([_view_row()])

    assert purge_namespace_falkor(repo, "ns") == 1

    select = next(
        (query, params) for query, params in repo.calls if "RETURN id(v) AS vid" in query
    )
    assert (
        "OPTIONAL MATCH (v)-[:CURRENT_ANCHOR|CONTRIBUTED_TO|HISTORY_ENTRY]->(da:TypedAssertion)"
        in select[0]
    )
    assert "WHERE id(da) IN $scalar_aids" in select[0]
    assert "WITH v, src_cnt, count(da) AS anchor_cnt" in select[0]
    assert "OR anchor_cnt > 0" in select[0]
    assert "OPTIONAL MATCH (v)-[:EVENT_HISTORY_ENTRY]->(de:TypedEventAssertion)" in select[0]
    assert "OR event_cnt > 0" in select[0]
    assert "[(v)-" not in select[0]
    assert select[1]["scalar_aids"] == [20]


def test_falkor_turn_purge_writes_one_view_in_one_statement() -> None:
    repo = _FalkorPurgeRepo([_view_row()])

    assert purge_namespace_falkor(repo, "ns") == 1

    writes = [(query, params) for query, params in repo.calls if "SET v.episode_uuids" in query]
    assert len(writes) == 1
    query, params = writes[0]
    blank = blank_view_text("v")

    assert "MATCH (v:Entity) WHERE id(v) = $vid" in query
    assert "AS was_current" in query and "AS was_retired" in query
    assert query.index("AS was_current") < query.index("SET v.episode_uuids")
    assert "REMOVE v.turn_evidence_uuid" in query
    assert "MERGE (rr:ViewProjectionRepair {repair_key: $repair_key_prefix + view_uuid})" in query
    assert query.count("WHEN was_current AND NOT was_retired") == 2
    assert query.count(blank) == 1
    assert query.index("MERGE (rr:ViewProjectionRepair") < query.index(blank)
    assert params["doomed_ids"] == ["turn-1"]
    assert params["scalar_aids"] == [20]
    assert all("id(v) = $vid" not in other for other, _ in repo.calls if other != query)


def _strip_string_literals_and_comments(query: str) -> str:
    """Query code with string literals and ``//`` comments blanked out."""
    kept: list[str] = []
    index = 0
    while index < len(query):
        char = query[index]
        if char in "'\"":
            quote = char
            index += 1
            while index < len(query):
                if query[index] == "\\" and index + 1 < len(query):
                    index += 2
                elif query[index] == quote:
                    index += 1
                    break
                else:
                    index += 1
            kept.append(" ")
        elif query.startswith("//", index):
            newline = query.find("\n", index)
            index = len(query) if newline < 0 else newline
        else:
            kept.append(char)
            index += 1
    return "".join(kept)


def _assert_balanced_brackets(query: str) -> str:
    """Assert every bracket in the query's code is balanced and properly nested."""
    stripped = _strip_string_literals_and_comments(query)
    closers = {")": "(", "]": "[", "}": "{"}
    stack: list[str] = []
    for char in stripped:
        if char in "([{":
            stack.append(char)
        elif char in ")]}":
            assert stack and stack.pop() == closers[char], (
                f"unbalanced or crossed {char!r} in erase statement"
            )
    assert not stack, f"unclosed {''.join(stack)!r} in erase statement"
    return stripped


def _bracket_depths(stripped: str) -> list[int]:
    depths: list[int] = []
    depth = 0
    for char in stripped:
        depths.append(depth)
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
    return depths


def _assert_blanking_at_receipt_clause_depth(query: str) -> None:
    """The blanking loop is a sibling clause, not nested inside the receipt loop."""
    stripped = _assert_balanced_brackets(query)
    depths = _bracket_depths(stripped)
    receipt = "FOREACH (repair IN view_repairs"
    blanking = "FOREACH (blanked IN"
    assert stripped.count(receipt) == 1
    assert stripped.count(blanking) == 1
    receipt_at = stripped.index(receipt)
    blanking_at = stripped.index(blanking)
    assert receipt_at < blanking_at
    assert depths[blanking_at] == depths[receipt_at]


def test_rendered_erase_statements_have_balanced_brackets_and_unnested_blanking() -> None:
    for fake in (_Neo4j, _FalkorNeo4j):
        memory = fake([[{"namespace_keys": ["project"]}], [{"memory_touched": 1}]])
        MemoryQueryRepository(memory).delete_memory_with_scalar_cascade(
            "evidence-1", operation_id="erase-1"
        )
        memory_erase = next(
            query for query, _ in memory.calls if "FOREACH (blanked IN" in query
        )
        _assert_blanking_at_receipt_clause_depth(memory_erase)

        namespace = fake([[{"deleted": 1}]])
        MemoryQueryRepository(namespace).delete_namespace_with_scalar_cascade(
            "group", "project", operation_id="op-1"
        )
        _assert_blanking_at_receipt_clause_depth(namespace.calls[0][0])

    turn_purge = _Neo4j([[{"c": 2}]])
    assert TurnEvidenceRepository(turn_purge).purge_namespace("project") == 2
    _assert_blanking_at_receipt_clause_depth(turn_purge.calls[0][0])

    per_view = _FalkorPurgeRepo([_view_row()])
    assert purge_namespace_falkor(per_view, "ns") == 1
    per_view_statement = next(
        query for query, _ in per_view.calls if "SET v.episode_uuids" in query
    )
    _assert_balanced_brackets(per_view_statement)


def test_every_dropped_property_needs_erase_work_and_every_emptied_name_is_a_clause() -> None:
    """A property outside the keep-list is work; each emptied field is tested by name."""
    predicate = view_needs_erase_work()
    blanked = blanked_property_names()
    assert not blanked & DROPPED_VIEW_PROPERTIES
    assert "any(k IN keys(v) WHERE NOT k IN $blanked_properties)" in predicate
    assert predicate.count("$node_uuid") == 2
    for name in EMPTIED_TEXT_PROPERTIES:
        assert f"coalesce(v.{name}, '') <> ''" in predicate
    for name in DROPPED_VIEW_PROPERTIES:
        assert name not in blanked


class _EraseViewStore:
    """A store answering the absent-target erase by statement content."""

    def __init__(
        self,
        view_namespaces: list[str],
        view_counts: list[dict[str, int]],
        *,
        leftover_notes_deleted: int = 0,
    ) -> None:
        self.view_namespaces = view_namespaces
        self.view_counts = list(view_counts)
        self.leftover_notes_deleted = leftover_notes_deleted
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kwargs: Any):
        self.calls.append((query, dict(params or {})))
        if "StaleAnchorVerification" in query:
            return [{"leftover_notes_deleted": self.leftover_notes_deleted}]
        if "AS view_namespace_keys" in query:
            return [{"view_namespace_keys": list(self.view_namespaces)}]
        if "AS namespace_keys" in query:
            return [{"namespace_keys": []}]
        if "AS fences" in query:
            return [self.view_counts.pop(0)] if self.view_counts else [{}]
        return []


def test_absent_target_blanks_views_per_namespace_before_the_edge_statement() -> None:
    store = _EraseViewStore(
        ["ns-a", "ns-b"],
        [
            {
                "dependent_views_retired": 2, "dependent_views_scrubbed": 3,
                "view_repairs_created": 1, "watermarks_reset": 0,
            },
            {
                "dependent_views_retired": 4, "dependent_views_scrubbed": 1,
                "view_repairs_created": 2, "watermarks_reset": 5,
            },
        ],
    )
    out = MemoryQueryRepository(store).delete_memory_with_scalar_cascade(
        "absent-1", operation_id="erase-1"
    )
    writes = [(query, params) for query, params in store.calls if "AS fences" in query]
    assert [params["namespace_key"] for _, params in writes] == ["ns-a", "ns-b"]
    for _, params in writes:
        assert params["node_uuid"] == "absent-1"
        assert params["operation_id"] == "erase-1"
        assert "view_key" in params["blanked_properties"]
    assert out["dependent_views_retired"] == 6
    assert out["dependent_views_scrubbed"] == 4
    assert out["view_repairs_created"] == 3
    assert out["watermarks_reset"] == 5
    assert out["touched"] is False
    read_at = next(
        index for index, (query, _) in enumerate(store.calls)
        if "AS view_namespace_keys" in query
    )
    write_at = [index for index, (query, _) in enumerate(store.calls) if "AS fences" in query]
    edge_at = next(
        index for index, (query, _) in enumerate(store.calls) if "fe:RELATES_TO" in query
    )
    assert read_at < write_at[0]
    assert max(write_at) < edge_at


def test_absent_target_with_no_matching_view_namespace_creates_no_fence() -> None:
    store = _EraseViewStore([], [])
    out = MemoryQueryRepository(store).delete_memory_with_scalar_cascade(
        "absent-2", operation_id="erase-2"
    )
    statements = [query for query, _ in store.calls]
    assert any("AS view_namespace_keys" in query for query in statements)
    assert not [query for query in statements if "AS fences" in query]
    assert not [query for query in statements if "EvidenceNamespaceFence" in query]
    assert out["dependent_views_retired"] == 0
    assert out["dependent_views_scrubbed"] == 0
    assert out["view_repairs_created"] == 0
    assert out["watermarks_reset"] == 0
    assert out["touched"] is False


@pytest.mark.parametrize("scope", [None, "ns-a"], ids=["unscoped", "scoped"])
def test_absent_target_deletes_stale_notes_between_the_views_and_the_edges(
    scope: str | None,
) -> None:
    """The stale-note cleanup runs after the View writes, before the edge statement."""
    store = _EraseViewStore(
        ["ns-a"],
        [{
            "dependent_views_retired": 1, "dependent_views_scrubbed": 2,
            "view_repairs_created": 0, "watermarks_reset": 0,
        }],
        leftover_notes_deleted=3,
    )
    out = MemoryQueryRepository(store).delete_memory_with_scalar_cascade(
        "absent-3", operation_id="erase-3", scope_namespace=scope
    )
    note_at = next(
        index for index, (query, _) in enumerate(store.calls)
        if "StaleAnchorVerification" in query
    )
    write_at = [index for index, (query, _) in enumerate(store.calls) if "AS fences" in query]
    edge_at = next(
        index for index, (query, _) in enumerate(store.calls) if "fe:RELATES_TO" in query
    )
    assert write_at and max(write_at) < note_at < edge_at
    note_query, note_params = store.calls[note_at]
    assert note_params["erased_uuids"] == ["absent-3"]
    if scope is None:
        assert "$namespace_key" not in note_query
        assert "namespace_key" not in note_params
    else:
        assert "END = $namespace_key" in note_query
        assert note_params["namespace_key"] == scope
    assert out["leftover_notes_deleted"] == 3
    assert out["leftover_views_scrubbed"] == 2
