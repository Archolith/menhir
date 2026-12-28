"""Offline tests for the candidate-universe capture (#469 Phase 2, Menhir half)."""

from __future__ import annotations

import asyncio
import inspect
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from graphiti_core.nodes import EntityNode

from menhir.infrastructure import graphiti_candidate_capture as cc
from menhir.infrastructure.graphiti_candidate_capture import (
    CANDIDATE_COMPLETE,
    CANDIDATE_INCOMPLETE,
    CANDIDATE_NOT_CAPTURED,
    CandidateCapture,
    capture_candidates,
    node_content_digest,
    report_filtered,
    report_read,
)
from menhir.infrastructure.graphiti_client import GraphitiClient


def _node(name: str = "Alice", summary: str = "a person", uuid: str = "u1", labels=None) -> EntityNode:
    return EntityNode(
        uuid=uuid, name=name, group_id="g", labels=labels or ["Entity"], summary=summary, attributes={}
    )


def _edge(fact: str = "A knows B", uuid: str = "e1") -> Any:
    return SimpleNamespace(
        uuid=uuid, name="KNOWS", fact=fact, source_node_uuid="s", target_node_uuid="t",
        valid_at=None, invalid_at=None, expired_at=None, attributes={}, group_id="g",
    )


# -- digests ------------------------------------------------------------------------------------


def test_node_digest_is_stable_and_ignores_uuid_and_embedding():
    a, b = _node(uuid="u1"), _node(uuid="u2")
    b.name_embedding = [0.1, 0.2]
    assert node_content_digest(a) == node_content_digest(b) == node_content_digest(a)


def test_summary_only_change_changes_the_digest():
    assert node_content_digest(_node(summary="x")) != node_content_digest(_node(summary="y"))


def _universe(*pools: list[Any]) -> dict[str, Any]:
    capture = CandidateCapture()
    for index, pool in enumerate(pools):
        capture.record_node_candidates(f"n{index}", pool)
    return capture.summary()


def test_empty_pool_and_one_candidate_pool_differ():
    empty, one = _universe([]), _universe([_node()])
    assert empty["status"] == one["status"] == CANDIDATE_COMPLETE
    assert empty["item_count"] == one["item_count"] == 1
    assert empty["universe_sha256"] != one["universe_sha256"]


def test_a_new_same_name_entity_changes_the_digest_with_no_llm_change():
    capture_a, capture_b = CandidateCapture(), CandidateCapture()
    capture_a.record_node_candidates("n0", [_node("Alice")])
    capture_b.record_node_candidates("n0", [_node("Alice"), _node("Alice", uuid="u9")])
    assert capture_a.node_llm_calls == capture_b.node_llm_calls == 0
    assert capture_a.summary()["universe_sha256"] != capture_b.summary()["universe_sha256"]


def test_pool_order_is_part_of_the_digest():
    a, b = _node("A", uuid="1"), _node("B", uuid="2")
    assert _universe([a, b])["universe_sha256"] != _universe([b, a])["universe_sha256"]


def test_items_are_keyed_by_ordinal_within_kind_and_key():
    capture = CandidateCapture()
    capture.record_node_candidates("n0", [_node("A")])
    capture.record_node_candidates("n0", [_node("B")])
    capture.record_edge_candidates("e0", [_edge()], [])
    keyed = {(i["kind"], i["key"], i["ordinal"]) for i in capture.keyed_items()}
    assert keyed == {("node_pool", "n0", 0), ("node_pool", "n0", 1), ("edge_pools", "e0", 0)}


def test_universe_does_not_depend_on_arrival_order():
    first, second = CandidateCapture(), CandidateCapture()
    first.record_node_candidates("n0", [_node("A")])
    first.record_node_candidates("n1", [_node("B")])
    second.record_node_candidates("n1", [_node("B")])
    second.record_node_candidates("n0", [_node("A")])
    assert first.summary()["universe_sha256"] == second.summary()["universe_sha256"]


def test_edge_pools_and_lookups_and_context_are_recorded():
    capture = CandidateCapture()
    capture.record_edge_candidates("e0", [_edge("f1")], [_edge("f2", uuid="e2")])
    capture.record_name_lookup(["b", "a"], ["g"], [])
    capture.record_endpoint_lookup(["x"], [_node()])
    capture.record_context_episodes([SimpleNamespace(uuid="p1", name="n", content="c", source="message")])
    kinds = sorted(i["kind"] for i in capture.keyed_items())
    assert kinds == ["context_episodes", "edge_pools", "endpoint_lookup", "name_lookup"]
    assert capture.summary()["status"] == CANDIDATE_COMPLETE


def test_a_changed_edge_fact_changes_the_digest():
    one, two = CandidateCapture(), CandidateCapture()
    one.record_edge_candidates("e0", [_edge("f1")], [])
    two.record_edge_candidates("e0", [_edge("f2")], [])
    assert one.summary()["universe_sha256"] != two.summary()["universe_sha256"]


# -- guards and hook reads ----------------------------------------------------------------------


@pytest.mark.parametrize("reason", ["view", "structural"])
def test_a_view_or_structural_node_in_a_pool_marks_the_capture_incomplete(reason):
    capture = CandidateCapture()
    capture.record_node_candidates("n0", [_node()])
    with capture_candidates(capture):
        report_filtered(_node(), reason)
    summary = capture.summary()
    assert summary["status"] == CANDIDATE_INCOMPLETE
    assert summary["universe_sha256"] is None
    assert summary["incomplete_reasons"] == [f"{reason}_node_in_pool"]


def test_excluded_self_candidates_do_not_mark_incomplete():
    capture = CandidateCapture()
    with capture_candidates(capture):
        report_filtered(_node(), "canonical_self")
        report_filtered(_node(), "")
    assert capture.summary()["status"] == CANDIDATE_COMPLETE


def test_hook_reads_join_the_universe_and_are_noop_without_a_capture():
    report_read("stored_edge_source", "e1", ["x"])  # no capture bound: nothing happens
    capture = CandidateCapture()
    with capture_candidates(capture):
        report_read("stored_edge_source", "e1", ["x"])
        report_read("stored_edge_said", "g:e1", [datetime(2026, 1, 1, tzinfo=timezone.utc)])
        report_read("canonical_self_lookup", "u1", [])
    items = capture.keyed_items()
    assert {i["kind"] for i in items} == {"stored_edge_source", "stored_edge_said", "canonical_self_lookup"}
    other = CandidateCapture()
    with capture_candidates(other):
        report_read("stored_edge_source", "e1", ["y"])
        report_read("stored_edge_said", "g:e1", [datetime(2026, 1, 1, tzinfo=timezone.utc)])
        report_read("canonical_self_lookup", "u1", [])
    assert capture.summary()["universe_sha256"] != other.summary()["universe_sha256"]


def test_not_captured_status():
    capture = CandidateCapture()
    capture.mark_not_captured()
    assert capture.summary()["status"] == CANDIDATE_NOT_CAPTURED


# -- the client's kwargs ------------------------------------------------------------------------


def _client(add_episode: Any) -> Any:
    return SimpleNamespace(client=SimpleNamespace(add_episode=add_episode))


async def _new_fork(*, name, episode_body, source_description, reference_time, group_id="",
                    new_episode_uuid=None, publish_fence=None, resolution_trace=None,
                    uuid_seed=None, prompt_attributes="all"):  # noqa: D401
    return None


async def _preserve_fork(*, name, episode_body, source_description, reference_time, group_id="",
                         new_episode_uuid=None, publish_fence=None, resolution_trace=None,
                         uuid_seed=None, prompt_attributes="all", uuid_seed_preserve=None):
    return None


async def _old_fork(*, name, episode_body, source_description, reference_time, group_id="",
                    new_episode_uuid=None, publish_fence=None):
    return None


def _kwargs(client: Any, uuid: str | None, receipt: Any = None) -> dict[str, Any]:
    return GraphitiClient._replay_kwargs(client, uuid, receipt)


def test_capture_off_passes_no_replay_kwargs():
    # Replay is bench-only for now: without a capture, production prompts stay unchanged.
    assert _kwargs(_client(_new_fork), "twin") == {}
    assert _kwargs(_client(_old_fork), "twin") == {}


def test_capture_on_passes_the_trace_and_seeds_from_the_twin():
    capture = CandidateCapture()
    with capture_candidates(capture):
        kwargs = _kwargs(_client(_new_fork), "twin-1")
    assert kwargs == {"prompt_attributes": "declared", "resolution_trace": capture, "uuid_seed": "twin-1"}
    assert capture.summary()["status"] == CANDIDATE_COMPLETE


def test_an_old_fork_leaves_the_capture_not_captured():
    capture = CandidateCapture()
    with capture_candidates(capture):
        kwargs = _kwargs(_client(_old_fork), "twin-1")
    assert kwargs == {}
    assert capture.summary()["status"] == CANDIDATE_NOT_CAPTURED


def test_no_twin_uuid_means_no_seed_and_an_incomplete_capture():
    capture = CandidateCapture()
    with capture_candidates(capture):
        kwargs = _kwargs(_client(_new_fork), None)
    assert "uuid_seed" not in kwargs
    assert capture.summary()["incomplete_reasons"] == ["no_twin_uuid_for_seed"]


_SELF_BIND_RECEIPTS = [
    SimpleNamespace(self_subject_endpoint=SimpleNamespace(namespace="alice"),
                    inferred_subject_endpoint=None, self_bind_mode="off", self_identity=None),
    SimpleNamespace(self_subject_endpoint=None,
                    inferred_subject_endpoint=SimpleNamespace(namespace="alice"),
                    self_bind_mode="off", self_identity=None),
]


@pytest.mark.parametrize("receipt", _SELF_BIND_RECEIPTS)
def test_a_possible_self_bind_on_a_fork_without_preserve_runs_unseeded(receipt):
    capture = CandidateCapture()
    with capture_candidates(capture):
        kwargs = _kwargs(_client(_new_fork), "twin-1", receipt)
    assert "uuid_seed" not in kwargs and kwargs["resolution_trace"] is capture
    assert capture.summary()["incomplete_reasons"] == ["uuid_seed_conflicts_with_self_bind"]


@pytest.mark.parametrize("receipt", _SELF_BIND_RECEIPTS)
def test_a_possible_self_bind_is_seeded_and_keeps_the_reserved_self_uuids(receipt):
    from menhir.domain.self_identity import (
        inferred_self_uuid_for_namespace,
        self_uuid_for_namespace,
    )

    capture = CandidateCapture()
    with capture_candidates(capture):
        kwargs = _kwargs(_client(_preserve_fork), "twin-1", receipt)
    assert kwargs["uuid_seed"] == "twin-1"
    assert kwargs["uuid_seed_preserve"] == {
        self_uuid_for_namespace("alice"),
        inferred_self_uuid_for_namespace("alice"),
    }
    assert capture.summary()["status"] == CANDIDATE_COMPLETE


def test_no_endpoint_passes_no_preserve_set():
    capture = CandidateCapture()
    with capture_candidates(capture):
        kwargs = _kwargs(_client(_preserve_fork), "twin-1")
    assert kwargs["uuid_seed"] == "twin-1" and "uuid_seed_preserve" not in kwargs


def test_the_fork_reseed_keeps_a_bound_self_node_and_its_edges():
    """The installed fork's reseed with Menhir's reserved set leaves the bound node where the
    pre-resolution hook looks for it, and the other uuids where an unbound run puts them."""
    seeded_uuids = pytest.importorskip("graphiti_core.seeded_uuids")
    if "preserve" not in inspect.signature(seeded_uuids.reseed_extraction).parameters:
        pytest.skip("installed fork has no reseed preserve")
    from graphiti_core.edges import EntityEdge
    from graphiti_core.nodes import EntityNode
    from menhir.domain.self_identity import self_uuid_for_namespace
    from menhir.infrastructure.graphiti_client import _self_bind_reserved_uuids

    me = self_uuid_for_namespace("alice")
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    nodes = [EntityNode(name=n, group_id="g") for n in ("A", "me", "C")]
    nodes[1].uuid = me  # what the bind did during extraction
    edges = [EntityEdge(group_id="g", source_node_uuid=me, target_node_uuid=nodes[2].uuid,
                        name="R", fact="f", created_at=now)]
    index_map = {n.uuid: [0] for n in nodes}
    seeded_uuids.reseed_extraction(
        "twin-1", nodes, edges, index_map, preserve=_self_bind_reserved_uuids(_SELF_BIND_RECEIPTS[0])
    )
    assert [n.uuid for n in nodes] == [
        seeded_uuids.seeded_uuid("twin-1", "node", 0), me, seeded_uuids.seeded_uuid("twin-1", "node", 2)
    ]
    assert (edges[0].source_node_uuid, edges[0].target_node_uuid) == (me, nodes[2].uuid)
    assert me in index_map


def test_an_enforce_mode_trusted_user_turn_without_an_endpoint_is_still_seeded():
    """The shipped default (enforce, trusted user turn, no declaration) must not disable D5."""
    from menhir.domain.self_identity import self_context_for_pending_episode
    from menhir.infrastructure.self_binding import SelfBindMode
    from menhir.domain.self_identity import GATE_APPROVED_HUMAN_SOURCES
    from menhir.infrastructure.graphiti_extraction_policy import (
        begin_extraction_receipt,
        clear_extraction_receipt,
    )

    identity = self_context_for_pending_episode(
        source=sorted(GATE_APPROVED_HUMAN_SOURCES)[0], namespace="ns", episode_uuid="twin-1",
        turn_evidence_uuid=None,
    )
    assert identity.evidence_kind is not None  # a trusted turn: the case the old predicate refused
    receipt = begin_extraction_receipt(
        "twin-1", "I moved to Lisbon.", self_identity=identity, self_bind_mode=SelfBindMode.ENFORCE,
        inferred_bind_mode=SelfBindMode.ENFORCE,
    )
    try:
        capture = CandidateCapture()
        with capture_candidates(capture):
            kwargs = _kwargs(_client(_new_fork), "twin-1", receipt)
    finally:
        clear_extraction_receipt()
    assert kwargs["uuid_seed"] == "twin-1"
    assert capture.summary()["status"] == CANDIDATE_COMPLETE


# -- exact scan under capture ---------------------------------------------------------------------


class _Stop(Exception):
    pass


def test_a_bound_capture_scans_exactly_instead_of_the_ann_path(monkeypatch):
    from graphiti_core.driver.operations.search_ops import SearchOperations
    from menhir.infrastructure import graphiti_vector_search as vs

    seen: list[str] = []

    async def stock_nodes(ops, driver, *args, **kwargs):
        seen.append("stock_nodes")
        return ["exact"]

    async def stock_edges(ops, driver, *args, **kwargs):
        seen.append("stock_edges")
        return ["exact"]

    monkeypatch.setattr(SearchOperations, "node_similarity_search", stock_nodes)
    monkeypatch.setattr(SearchOperations, "edge_similarity_search", stock_edges)
    operations = vs.MenhirSearchOperations()

    async def usable(*args, **kwargs):
        raise _Stop("the ANN catalog must not be consulted under capture")

    monkeypatch.setattr(operations, "_usable", usable)
    driver = SimpleNamespace(provider=None)

    async def run() -> list[Any]:
        a = await operations.node_similarity_search(
            driver, [0.1], SimpleNamespace(), ["g"], 5, 0.1
        )
        b = await operations.edge_similarity_search(
            driver, [0.1], SimpleNamespace(edge_uuids=None, edge_source_node_uuids=None,
                                           edge_target_node_uuids=None), ["g"], 5, 0.1
        )
        return [a, b]

    with capture_candidates(CandidateCapture()):
        assert asyncio.run(run()) == [["exact"], ["exact"]]
    assert seen == ["stock_nodes", "stock_edges"]
    with pytest.raises(_Stop):
        asyncio.run(run())  # no capture: the ANN path is consulted again


def test_the_ann_queries_break_ties_by_uuid():
    import inspect

    from menhir.infrastructure import graphiti_vector_search as vs

    source = inspect.getsource(vs.MenhirSearchOperations)
    assert "ORDER BY score DESC, n.uuid ASC LIMIT" in source
    assert "ORDER BY score DESC, e.uuid ASC LIMIT" in source

# -- clocks ---------------------------------------------------------------------------------------


def test_a_missing_reference_time_marks_the_capture_incomplete():
    from menhir.services.enrichment_steps import coerce_reference_time

    capture = CandidateCapture()
    with capture_candidates(capture):
        coerce_reference_time(datetime(2026, 1, 1, tzinfo=timezone.utc))
        assert capture.summary()["status"] == CANDIDATE_COMPLETE
        coerce_reference_time(None)
    assert capture.summary()["incomplete_reasons"] == ["no_reference_time"]


def test_a_recorded_reference_time_is_used_unchanged():
    from menhir.services.enrichment_steps import coerce_reference_time

    recorded = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    with capture_candidates(CandidateCapture()):
        assert coerce_reference_time(recorded) == recorded


def test_relationless_repair_timestamps_use_the_recorded_time_under_capture():
    from menhir.infrastructure.graphiti_extraction_policy import _relationless_repair_previous_episodes

    recorded = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    episode = SimpleNamespace(valid_at=None, created_at=recorded, group_id="g")
    capture = CandidateCapture()
    with capture_candidates(capture):
        out = _relationless_repair_previous_episodes(episode, [], ("hello",))
    assert out[0].valid_at == recorded and out[0].created_at == recorded
    assert capture.summary()["status"] == CANDIDATE_COMPLETE
    bare = SimpleNamespace(valid_at=None, created_at=None, group_id="g")
    with capture_candidates(capture):
        _relationless_repair_previous_episodes(bare, [], ("hello",))
    assert capture.summary()["incomplete_reasons"] == ["clock_utc_now_in_relationless_repair"]


def test_relationless_repair_is_unchanged_without_a_capture():
    from menhir.infrastructure.graphiti_extraction_policy import _relationless_repair_previous_episodes

    recorded = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    episode = SimpleNamespace(valid_at=None, created_at=recorded, group_id="g")
    out = _relationless_repair_previous_episodes(episode, [], ("hello",))
    assert out[0].valid_at != recorded  # the original behaviour: the wall clock


# -- anchored time follows the uuid reseed ------------------------------------------------------


def test_anchored_time_results_follow_a_uuid_reseed():
    from menhir.infrastructure.anchored_time import AnchoredTimeReport, AnchoredTimeResult
    from menhir.infrastructure.graphiti_extraction_policy import _follow_uuid_reseed

    def result(uuid: str, anchor_ref: str | None = None) -> AnchoredTimeResult:
        return AnchoredTimeResult(
            edge_uuid=uuid, fact_index=0, expression=None, basis="b", kind="point_event", granularity=None,
            window_start=None, window_end=None, anchor_ref=anchor_ref, anchor_offset=None, planned_window=None,
            guard=None, written=False, reason="plan", graphiti_valid_at=None, new_valid_at=None,
        )

    edge, other = SimpleNamespace(uuid="old-1"), SimpleNamespace(uuid="old-2")
    report = AnchoredTimeReport(status="ok", expiry=True)
    # old-2 is anchored on the fact of old-1; an "event" anchor is free text and stays as it is.
    report.results = (result("old-1"), result("old-2", anchor_ref="old-1"), result("old-3", "the wedding"))
    report._edge_refs = [("old-1", edge), ("old-2", other)]
    edge.uuid, other.uuid = "seeded-1", "seeded-2"  # what the fork's reseed does, in place
    _follow_uuid_reseed(report)
    expected = [("seeded-1", None), ("seeded-2", "seeded-1"), ("old-3", "the wedding")]
    assert [(r.edge_uuid, r.anchor_ref) for r in report.results] == expected
    _follow_uuid_reseed(report)  # idempotent
    assert [(r.edge_uuid, r.anchor_ref) for r in report.results] == expected


# -- setting --------------------------------------------------------------------------------------


def test_the_setting_is_off_by_default_and_follows_the_environment(monkeypatch):
    from menhir.config import MemorySettings
    from menhir.services.enrichment_steps import replay_capture_enabled

    monkeypatch.delenv("MENHIR_GRAPHITI_REPLAY_CAPTURE", raising=False)
    assert MemorySettings.from_env().graphiti_replay_capture is False
    ctx = SimpleNamespace(graphiti_replay_capture=None)
    assert replay_capture_enabled(ctx) is False
    monkeypatch.setenv("MENHIR_GRAPHITI_REPLAY_CAPTURE", "true")
    assert MemorySettings.from_env().graphiti_replay_capture is True
    assert replay_capture_enabled(ctx) is True
    assert replay_capture_enabled(SimpleNamespace(graphiti_replay_capture=False)) is False


def test_module_constants():
    assert cc.CANDIDATE_DIGEST_VERSION == "4"


_BOOKKEEPING = {
    "conflict_group_id": "g-1",
    "conflict_created_at": "2026-01-01T00:00:00Z",
    "conflict_pending_since": "2026-01-02T00:00:00Z",
}


def _flagged(**attrs: Any) -> EntityNode:
    node = _node()
    node.attributes = dict(attrs)
    return node


def test_conflict_bookkeeping_values_do_not_change_the_node_digest():
    other = {
        "conflict_group_id": "g-2",
        "conflict_created_at": "2027-05-05T00:00:00Z",
        "conflict_pending_since": "2027-05-06T00:00:00Z",
    }
    assert node_content_digest(_flagged(**_BOOKKEEPING)) == node_content_digest(_flagged(**other))


def test_conflict_bookkeeping_presence_changes_the_node_digest():
    assert node_content_digest(_flagged(**_BOOKKEEPING)) != node_content_digest(_flagged())


def test_conflict_status_changes_the_node_digest():
    a = _flagged(conflict_status="unresolved")
    b = _flagged(conflict_status="pending_llm_review")
    assert node_content_digest(a) != node_content_digest(b)


def test_conflict_bookkeeping_is_presence_only_on_edges_too():
    a, b, c = _edge(), _edge(), _edge()
    a.attributes = dict(_BOOKKEEPING)
    b.attributes = {**_BOOKKEEPING, "conflict_group_id": "g-other"}
    assert cc.edge_content_digest(a) == cc.edge_content_digest(b)
    assert cc.edge_content_digest(a) != cc.edge_content_digest(c)
    b.attributes["conflict_status"] = "unresolved"
    assert cc.edge_content_digest(a) != cc.edge_content_digest(b)


def test_edge_expiry_stamp_is_presence_only_but_world_times_are_not():
    """D8: Graphiti stamps ``expired_at = utc_now()`` when it invalidates an edge, so a replay that
    invalidates the same edge later must still match; ``valid_at``/``invalid_at`` come from the model."""
    from datetime import UTC, datetime

    a, b, live = _edge(), _edge(), _edge()
    a.expired_at = datetime(2026, 12, 1, 20, 7, 55, tzinfo=UTC)
    b.expired_at = datetime(2026, 12, 1, 20, 11, 4, tzinfo=UTC)
    assert cc.edge_content_digest(a) == cc.edge_content_digest(b)
    assert cc.edge_content_digest(a) != cc.edge_content_digest(live)
    b.invalid_at = datetime(2020, 1, 1, tzinfo=UTC)
    assert cc.edge_content_digest(a) != cc.edge_content_digest(b)
    b.invalid_at, b.valid_at = a.invalid_at, datetime(2020, 1, 1, tzinfo=UTC)
    assert cc.edge_content_digest(a) != cc.edge_content_digest(b)


def test_presence_only_keys_are_not_read_by_the_policy():
    """A decision that reads one of these keys must revisit the presence-only reduction."""
    from pathlib import Path

    import menhir.infrastructure.graphiti_resolution_policy as policy

    text = Path(policy.__file__).read_text(encoding="utf-8")
    for key in cc._PRESENCE_ONLY_KEYS - {"created_at", "last_accessed"}:
        assert f'"{key}"' not in text and f"'{key}'" not in text, key


@pytest.mark.parametrize("configured", [True, False])
async def test_the_configured_setting_reaches_the_worker_context(
    monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    """bootstrap -> configure(graphiti_replay_capture=...) -> EnrichmentContext."""
    from menhir.services import ingest_worker as iw
    from menhir.services.enrichment_steps import replay_capture_enabled
    from tests.test_assistant_turn_store_only import _claim, _recorder
    from tests.test_store_only_ingest import _Adapter, _Svc

    monkeypatch.setenv("MENHIR_GRAPHITI_REPLAY_CAPTURE", "true" if not configured else "false")
    rec = SimpleNamespace(order=[])
    seen: dict[str, Any] = {}
    monkeypatch.setattr(iw, "EnrichmentContext", lambda **kw: SimpleNamespace(**kw))
    for attr, name, result in (
        ("embed_episode_content", "embed", None), ("finalize_from_link", "reconcile", False),
        ("run_preflight_rejection", "preflight", False), ("handle_enrichment_failure", "failure", None),
    ):
        monkeypatch.setattr(iw, attr, _recorder(rec, name, result))

    async def fake_extraction(ctx: Any, *, finalize_under_gate: bool) -> None:
        seen["enabled"] = replay_capture_enabled(ctx)

    async def failure(ctx: Any, exc: BaseException) -> None:
        seen["exc"] = exc

    monkeypatch.setattr(iw, "handle_enrichment_failure", failure)
    monkeypatch.setattr(iw, "run_graphiti_extraction", fake_extraction)
    svc = _Svc(_Adapter(_claim(turn_role="user"), finished=True))
    svc._assistant_turns_store_only = True
    svc.configure(graphiti_replay_capture=configured)
    await svc._process_pending_episode("ep-1")
    # The setting wins over the opposite env var.
    assert seen.get("enabled") is configured, (rec.order, repr(seen.get("exc")))


async def test_the_correlation_search_result_list_is_captured_in_full() -> None:
    """D0 (b) point 2: the whole search_scored list, the self-hit and empty results included."""
    from menhir.infrastructure.graphiti_candidate_capture import bound_candidate_capture
    from menhir.services.correlation_service_checks import scan_node

    class _Search:
        def __init__(self, hits: list[tuple[str, str, float]]) -> None:
            self.hits = hits

        async def search_scored(self, query: str, **kw: Any) -> list[tuple[str, str, float]]:
            return self.hits

    async def classify(a: str, b: str, score: float) -> tuple[str, Any]:
        return "none", None

    async def universe(hits: list[tuple[str, str, float]]) -> tuple[list[Any], str]:
        capture = CandidateCapture()
        async with bound_candidate_capture(capture):
            await scan_node(classify, _Search(hits), "n1", "Alice", group_ids=["g"],
                            num_results=5, stop_on_drop=False)
        entries = [e for e in capture._entries if e[0] == "correlation_search"]
        return entries, capture.summary()["universe_sha256"]

    (entry,), with_self = await universe([("n1", "Alice", 0.9), ("n2", "Alyce", 0.5)])
    assert entry[1] == "n1" and len(entry[2][0]) == 2  # the excluded self-hit is still recorded
    (empty,), empty_sha = await universe([])
    assert empty[2] == ((),)
    _, without_self = await universe([("n2", "Alyce", 0.5)])
    assert len({with_self, empty_sha, without_self}) == 3
