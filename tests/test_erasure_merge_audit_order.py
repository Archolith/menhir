"""Merge-audit erasure order: the pre-cascade pass and the present episode scrub (issue #904)."""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

import pytest

from menhir.infrastructure.memory_queries import MemoryQueryRepository
from tests.test_erasure_coordinator import FakeAdapter, _coordinator

U1 ="11111111-2222-3333-4444-555555555555"
U2 = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
A1 = "11111111-1111-1111-1111-111111111111"
A2 = "22222222-2222-2222-2222-222222222222"
A3 = "33333333-3333-3333-3333-333333333333"
LIVE = "44444444-4444-4444-4444-444444444444"
M1 = "55555555-5555-5555-5555-555555555555"
M2 = "66666666-6666-6666-6666-666666666666"
SURVIVOR = "77777777-7777-7777-7777-777777777777"
OTHER = "88888888-8888-8888-8888-888888888888"


class _FakeGraph:
    """Fake neo4j store: one dict per ``:Entity`` node; records every statement it is sent."""

    def __init__(
        self,
        nodes: list[dict[str, Any]],
        *,
        cas_misses: int = 0,
        on_cas: Any = None,
    ) -> None:
        self.nodes = {str(node["uuid"]): node for node in nodes}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.cas_writes = 0
        self.cas_misses = cas_misses
        self.on_cas = on_cas

    def execute(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        params = dict(params or {})
        self.calls.append((query, params))
        if "MATCH (e:Entity)" in query:
            return [{"uuid": uuid} for uuid in params["ids"] if uuid in self.nodes]
        if "MATCH (holder:Entity)" in query:
            return [
                {"merged_from": list(node.get("merged_from") or [])}
                for uuid, node in self.nodes.items()
                if uuid not in params["targets"]
                and set(node.get("merged_from") or []) & set(params["ids"])
            ]
        if "SET s.merge_audit = $new" in query:
            return self._compare_and_set(params)
        if "MATCH (s:Entity {uuid: $uuid})" in query:
            return self._single_node(query, params)
        return [
            {
                "uuid": node["uuid"],
                "merge_audit": list(node.get("merge_audit") or []),
                "merged_from": list(node.get("merged_from") or []),
            }
            for node in self.nodes.values()
        ]

    def _compare_and_set(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.cas_writes += 1
        if self.on_cas is not None:
            self.on_cas(self, params)
        node = self.nodes.get(params["uuid"])
        if self.cas_writes <= self.cas_misses or node is None:
            return [{"updated": 0}]
        if list(node.get("merge_audit") or []) != params["old"]:
            return [{"updated": 0}]
        node["merge_audit"] = list(params["new"])
        return [{"updated": 1}]

    def _single_node(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        node = self.nodes.get(params["uuid"])
        if node is None:
            return []
        if "s.merge_audit AS merge_audit" in query:
            return [{
                "merge_audit": list(node.get("merge_audit") or []),
                "merged_from": list(node.get("merged_from") or []),
            }]
        return [{"updated": 1}]

    def statements_with(self, marker: str) -> list[tuple[str, dict[str, Any]]]:
        return [(query, params) for query, params in self.calls if marker in query]


def _entry(**fields: Any) -> str:
    return json.dumps(fields)


def _tombstoned(entry: str) -> dict[str, Any]:
    return json.loads(entry)


def _scrub_pre(graph: _FakeGraph, targets: list[str], **kwargs: Any) -> dict[str, Any]:
    return MemoryQueryRepository(graph).scrub_merge_audit_before_erase(targets, **kwargs)


def _scrub_after(graph: _FakeGraph, targets: list[str], **kwargs: Any) -> dict[str, Any]:
    return MemoryQueryRepository(graph).scrub_merge_audit_for_episodes(targets, **kwargs)


def test_candidate_query_is_namespace_scoped_with_parenthesised_target_branch() -> None:
    graph = _FakeGraph([{"uuid": SURVIVOR, "merge_audit": []}])
    _scrub_pre(graph, [U1], namespace="ns-a")
    query, params = graph.calls[0]
    assert "WHERE ($tenant_namespaces IS NULL OR" in query
    assert "AND (s.uuid IN $all" in query
    assert "coalesce(s.merged_from, []) AS merged_from" in query
    assert params["all"] == [U1]
    assert params["tenant_namespaces"] == ["ns-a"]


def test_target_survivor_tombstones_every_entry_and_reports_ids() -> None:
    tombstoned_already = _entry(erased=True, absorbed_uuid=A3, survivor_uuid=SURVIVOR)
    graph = _FakeGraph([{
        "uuid": SURVIVOR,
        "merge_audit": [
            _entry(absorbed_uuid=A1, survivor_uuid=SURVIVOR, mentioned_by_episodes=[U1]),
            _entry(absorbed_uuid=A2, survivor_uuid=SURVIVOR, retention_sources=[U2]),
            tombstoned_already,
            _entry(split_audit="split", survivor_uuid=SURVIVOR),
        ],
        "merged_from": [M1],
    }])
    result = _scrub_pre(graph, [SURVIVOR], receipt_op="journal")

    assert result["merge_audits_tombstoned"] == 3
    assert result["merge_audits_unscrubbed"] == 0
    assert result["merge_absorbed_uuids"] == [M1, A1, A2, A3]
    node = graph.nodes[SURVIVOR]
    assert _tombstoned(node["merge_audit"][0])["erased"] is True
    assert _tombstoned(node["merge_audit"][0])["absorbed_uuid"] == A1
    assert node["merge_audit"][2] == tombstoned_already
    assert _tombstoned(node["merge_audit"][3])["absorbed_uuid"] is None
    _query, params = graph.statements_with("SET s.merge_audit = $new")[0]
    assert params["absorbed"] == result["merge_absorbed_uuids"]


def test_merged_from_with_null_merge_audit_writes_receipt_only() -> None:
    graph = _FakeGraph([{"uuid": SURVIVOR, "merge_audit": None, "merged_from": [M1]}])
    result = _scrub_pre(graph, [SURVIVOR], receipt_op="journal")

    assert result["merge_audits_tombstoned"] == 0
    assert result["merge_absorbed_uuids"] == [M1]
    assert graph.statements_with("SET s.merge_audit = $new") == []
    receipt = graph.statements_with("ErasurePurgeReceipt")
    assert len(receipt) == 1
    assert receipt[0][1]["absorbed"] == [M1]
    assert receipt[0][1]["receipt_op"] == "journal"


def test_merged_from_without_receipt_op_writes_nothing() -> None:
    graph = _FakeGraph([{"uuid": SURVIVOR, "merge_audit": None, "merged_from": [M1]}])
    result = _scrub_pre(graph, [SURVIVOR])

    assert result == {
        "merge_audits_tombstoned": 0,
        "merge_absorbed_uuids": [M1],
        "merge_audits_unscrubbed": 0,
    }
    assert graph.statements_with("SET") == []


def test_non_target_survivor_hit_only_in_survivor_keys_is_tombstoned_not_reported() -> None:
    graph = _FakeGraph([{
        "uuid": OTHER,
        "merge_audit": [
            _entry(absorbed_uuid=A1, survivor_episodes_before=[U1]),
            _entry(absorbed_uuid=A2, survivor_retention_sources_before=[U1]),
        ],
    }])
    result = _scrub_pre(graph, [U1], receipt_op="journal")

    assert result["merge_audits_tombstoned"] == 2
    assert result["merge_absorbed_uuids"] == []
    _query, params = graph.statements_with("SET s.merge_audit = $new")[0]
    assert params["absorbed"] == []


def test_non_target_survivor_own_hit_is_reported() -> None:
    graph = _FakeGraph([{
        "uuid": OTHER,
        "merge_audit": [_entry(absorbed_uuid=A1, mentioned_by_episodes=[U1])],
    }])
    result = _scrub_pre(graph, [U1], receipt_op="journal")

    assert result["merge_audits_tombstoned"] == 1
    assert result["merge_absorbed_uuids"] == [A1]
    assert graph.statements_with("SET s.merge_audit = $new")[0][1]["absorbed"] == [A1]


def test_existing_tombstone_is_not_recounted_by_either_method() -> None:
    tombstone = _entry(erased=True, absorbed_uuid=U1, survivor_uuid=OTHER)
    graph = _FakeGraph([{"uuid": OTHER, "merge_audit": [tombstone]}])

    after = _scrub_after(graph, [U1])
    assert after == {
        "merge_audits_tombstoned": 0, "merge_absorbed_uuids": [], "merge_audits_unscrubbed": 0
    }
    assert graph.statements_with("SET s.merge_audit") == []
    assert graph.nodes[OTHER]["merge_audit"] == [tombstone]

    before = _scrub_pre(graph, [U1])
    assert before == {
        "merge_audits_tombstoned": 0, "merge_absorbed_uuids": [], "merge_audits_unscrubbed": 0
    }
    assert graph.nodes[OTHER]["merge_audit"] == [tombstone]


def test_existing_tombstone_on_target_survivor_is_reported_not_rewritten() -> None:
    tombstone = _entry(erased=True, absorbed_uuid=A3, survivor_uuid=SURVIVOR)
    graph = _FakeGraph([{"uuid": SURVIVOR, "merge_audit": [tombstone]}])
    result = _scrub_pre(graph, [SURVIVOR])

    assert result["merge_audits_tombstoned"] == 0
    assert result["merge_absorbed_uuids"] == [A3]
    assert graph.nodes[SURVIVOR]["merge_audit"] == [tombstone]


def test_live_absorbed_id_is_dropped_from_params_and_result() -> None:
    graph = _FakeGraph([
        {"uuid": LIVE},
        {
            "uuid": SURVIVOR,
            "merge_audit": [
                _entry(absorbed_uuid=LIVE, survivor_uuid=SURVIVOR),
                _entry(absorbed_uuid=A2, survivor_uuid=SURVIVOR),
            ],
        },
    ])
    result = _scrub_pre(graph, [SURVIVOR], receipt_op="journal")

    assert result["merge_absorbed_uuids"] == [A2]
    _query, params = graph.statements_with("SET s.merge_audit = $new")[0]
    assert params["absorbed"] == [A2]


def test_an_id_owned_by_an_unmerged_live_entity_is_not_reported() -> None:
    """A2 -> LIVE -> SURVIVOR, then LIVE is unmerged: SURVIVOR still lists A2, LIVE owns it."""
    inherited = _entry(absorbed_uuid=A2, survivor_uuid=LIVE)
    graph = _FakeGraph([
        {"uuid": LIVE, "merged_from": [A2], "merge_audit": [inherited]},
        {
            "uuid": SURVIVOR,
            "merged_from": [A2, A1],
            "merge_audit": [inherited, _entry(absorbed_uuid=A1, survivor_uuid=SURVIVOR)],
        },
    ])
    result = _scrub_pre(graph, [SURVIVOR], receipt_op="journal")

    assert result["merge_absorbed_uuids"] == [A1]
    assert result["merge_audits_unscrubbed"] == 0
    assert graph.nodes[LIVE]["merge_audit"] == [inherited]


def test_an_owned_id_is_reported_although_a_live_entity_lists_it_too() -> None:
    """A2 -> SURVIVOR -> LIVE, then SURVIVOR is unmerged: LIVE's claim on A2 is the stale one."""
    entry = _entry(absorbed_uuid=A2, survivor_uuid=SURVIVOR)
    graph = _FakeGraph([
        {"uuid": LIVE, "merged_from": [A2]},
        {"uuid": SURVIVOR, "merged_from": [A2], "merge_audit": [entry]},
    ])
    assert _scrub_pre(graph, [SURVIVOR])["merge_absorbed_uuids"] == [A2]


def test_a_chain_through_absorbed_entities_is_owned_by_the_survivor() -> None:
    graph = _FakeGraph([{
        "uuid": SURVIVOR,
        "merged_from": [A1, A2, A3],
        "merge_audit": [
            _entry(absorbed_uuid=A1, survivor_uuid=SURVIVOR),
            _entry(absorbed_uuid=A2, survivor_uuid=A1),
            _entry(absorbed_uuid=A3, survivor_uuid=A2),
        ],
    }])
    assert _scrub_pre(graph, [SURVIVOR])["merge_absorbed_uuids"] == [A1, A2, A3]


def test_an_inherited_entry_that_holds_erased_text_is_still_reported() -> None:
    graph = _FakeGraph([{
        "uuid": SURVIVOR,
        "merged_from": [A2],
        "merge_audit": [
            _entry(absorbed_uuid=A2, survivor_uuid=LIVE, mentioned_by_episodes=[M1])
        ],
    }])
    assert _scrub_pre(graph, [SURVIVOR, M1])["merge_absorbed_uuids"] == [A2]


def test_an_unexplained_id_that_a_live_entity_lists_is_kept_and_counted() -> None:
    graph = _FakeGraph([
        {"uuid": LIVE, "merged_from": [A2]},
        {"uuid": SURVIVOR, "merged_from": [A2, A1]},
    ])
    result = _scrub_pre(graph, [SURVIVOR])

    assert result["merge_absorbed_uuids"] == [A1]
    assert result["merge_audits_unscrubbed"] == 1


@pytest.mark.parametrize("deleted", [True, False], ids=["deleted", "stripped"])
def test_ids_survive_when_the_survivor_goes_away_before_the_write(deleted: bool) -> None:
    def lose_history(store: _FakeGraph, _params: dict[str, Any]) -> None:
        if deleted:
            del store.nodes[SURVIVOR]
        else:
            store.nodes[SURVIVOR]["merge_audit"] = []
        store.on_cas = None

    graph = _FakeGraph(
        [{"uuid": SURVIVOR, "merge_audit": [_entry(absorbed_uuid=A1)]}], on_cas=lose_history
    )
    assert _scrub_pre(graph, [SURVIVOR])["merge_absorbed_uuids"] == [A1]


def test_compare_and_set_retry_rereads_merge_audit_and_merged_from() -> None:
    def add_concurrent_entry(store: _FakeGraph, _params: dict[str, Any]) -> None:
        node = store.nodes[SURVIVOR]
        node["merge_audit"] = list(node["merge_audit"]) + [
            _entry(absorbed_uuid=A3, survivor_uuid=SURVIVOR)
        ]
        node["merged_from"] = [M2]
        store.on_cas = None

    graph = _FakeGraph(
        [{"uuid": SURVIVOR, "merge_audit": [_entry(absorbed_uuid=A1)]}], on_cas=add_concurrent_entry
    )
    result = _scrub_pre(graph, [SURVIVOR])

    assert result["merge_audits_tombstoned"] == 2
    assert result["merge_absorbed_uuids"] == [M2, A1, A3]
    assert all(_tombstoned(e)["erased"] is True for e in graph.nodes[SURVIVOR]["merge_audit"])


def test_compare_and_set_lost_twice_warns_and_counts_unscrubbed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    graph = _FakeGraph(
        [{"uuid": SURVIVOR, "merge_audit": [_entry(absorbed_uuid=A1)]}], cas_misses=2
    )
    with caplog.at_level(logging.WARNING, logger="menhir.infrastructure.memory_queries"):
        result = _scrub_pre(graph, [SURVIVOR], receipt_op="journal")

    assert result["merge_audits_tombstoned"] == 0
    assert result["merge_audits_unscrubbed"] == 1
    assert result["merge_absorbed_uuids"] == [A1]
    assert graph.cas_writes == 2
    assert graph.nodes[SURVIVOR]["merge_audit"] == [_entry(absorbed_uuid=A1)]
    assert any(
        "lost a compare-and-set twice" in record.getMessage()
        and SURVIVOR in record.getMessage()
        for record in caplog.records
    )
    receipt_only = [
        params for query, params in graph.statements_with("ErasurePurgeReceipt")
        if "SET s.merge_audit" not in query
    ]
    assert receipt_only == [{
        "uuid": SURVIVOR,
        "node_uuid": SURVIVOR,
        "receipt_op": "journal",
        "absorbed": [A1],
    }]


def test_unparseable_entry_is_left_in_place_and_counted_once() -> None:
    bad = f"not json but mentions {U1}"
    target_bad = f"also not json, names {SURVIVOR}"
    graph = _FakeGraph([
        {"uuid": OTHER, "merge_audit": [bad, _entry(absorbed_uuid=A1, mentioned_by_episodes=[U1])]},
        {"uuid": SURVIVOR, "merge_audit": [target_bad]},
    ])
    result = _scrub_pre(graph, [U1, SURVIVOR])

    assert result["merge_audits_unscrubbed"] == 2
    assert result["merge_audits_tombstoned"] == 1
    assert graph.nodes[OTHER]["merge_audit"][0] == bad
    assert graph.nodes[SURVIVOR]["merge_audit"] == [target_bad]


def test_coordinator_scrubs_before_first_delete_and_records_its_ids(tmp_path) -> None:
    adapter = FakeAdapter(present=True)
    coord = _coordinator(tmp_path, adapter)
    order: list[str] = []
    recorded_before_delete: list[str] = []

    def scrub_before(targets, **kwargs):
        order.append("scrub_before")
        return {
            "merge_audits_tombstoned": 1,
            "merge_absorbed_uuids": ["absorbed-1"],
            "merge_audits_unscrubbed": 2,
        }

    def delete_detailed(target, **kwargs):
        order.append("delete")
        with sqlite3.connect(tmp_path / "t.db") as conn:
            recorded_before_delete.extend(
                row[0]
                for row in conn.execute(
                    "SELECT subject_value FROM erasure_subjects "
                    "WHERE subject_type = 'DERIVED_UUID'"
                )
            )
        return {"touched": True}

    adapter.scrub_merge_audit_before_erase = scrub_before
    adapter.delete_memory_detailed = delete_detailed

    out = coord.erase_memory("root")

    assert out["reason"] == "erased_incomplete"  # the two unreadable entries are reported
    assert order[:2] == ["scrub_before", "delete"]
    assert "absorbed-1" in recorded_before_delete
    assert out["derived"]["merge_audits_unscrubbed"] == 2


@pytest.mark.parametrize(
    ("pre_unscrubbed", "post_unscrubbed"),
    [(2, 3), (3, 2)],
)
def test_unscrubbed_is_max_of_both_passes(
    tmp_path, pre_unscrubbed: int, post_unscrubbed: int
) -> None:
    adapter = FakeAdapter(present=True)
    adapter.delete_memory_detailed = lambda *_a, **_k: {"touched": True}
    adapter.scrub_merge_audit_before_erase = lambda *_a, **_k: {
        "merge_audits_unscrubbed": pre_unscrubbed,
    }
    adapter.scrub_merge_audit_for_episodes = lambda *_a, **_k: {
        "merge_audits_unscrubbed": post_unscrubbed,
    }
    coord = _coordinator(tmp_path, adapter)

    out = coord.erase_memory("root")

    assert out["derived"]["merge_audits_unscrubbed"] == max(
        pre_unscrubbed, post_unscrubbed
    )


def test_pre_scrub_unscrubbed_survives_non_dict_later_result(tmp_path) -> None:
    adapter = FakeAdapter(present=True)
    adapter.delete_memory_detailed = lambda *_a, **_k: {"touched": True}
    adapter.scrub_merge_audit_before_erase = lambda *_a, **_k: {
        "merge_audits_unscrubbed": 2,
    }
    adapter.scrub_merge_audit_for_episodes = lambda *_a, **_k: None
    coord = _coordinator(tmp_path, adapter)

    out = coord.erase_memory("root")

    assert out["derived"]["merge_audits_unscrubbed"] == 2
