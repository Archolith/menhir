"""#469: BM25 lane rankings are recorded at capture and served in a replay.

BM25 scores use statistics over the whole fulltext index, so a replay into another database ranks
near-ties differently. The capture binds the fork's ``FulltextRanking`` hook; the observation keeps
each ranking by key digest and ordinal; ``ReplayContext`` serves it.
"""

from __future__ import annotations

import json

import pytest
from graphiti_core.search.search_filters import SearchFilters

from menhir.domain.graphiti_observation import GraphitiObservation
from menhir.infrastructure.graphiti_candidate_capture import (
    CandidateCapture,
    capture_candidates,
    fulltext_ranking_key_sha256,
)
from menhir.infrastructure.graphiti_fulltext_ranking import (
    active_fulltext_ranking,
    fulltext_ranking_key,
)
from menhir.infrastructure.graphiti_observation_store import build_observation
from menhir.infrastructure.graphiti_replay_serving import (
    ReplayContext,
    ReplayDiverged,
    ReplayMiss,
    bound_replay_context,
)
from menhir.infrastructure.graphiti_request_log import GraphitiRequestLog

KEY = fulltext_ranking_key("node", "the user's dog", SearchFilters(), ["lme-x"], 20)
OTHER = fulltext_ranking_key("edge", "the user's dog", SearchFilters(), ["lme-x"], 20)


def test_a_capture_binds_the_hook_and_records_rankings_by_key_and_arrival():
    capture = CandidateCapture()
    assert active_fulltext_ranking() is None
    with capture_candidates(capture):
        hook = active_fulltext_ranking()
        assert hook is not None
        assert hook.ranking("node", KEY) is None  # no replay bound: run the search
        hook.observed("node", KEY, ["b", "a"])
        hook.observed("edge", OTHER, [])
        hook.observed("node", KEY, ["a"])
    assert active_fulltext_ranking() is None

    k, o = fulltext_ranking_key_sha256(KEY), fulltext_ranking_key_sha256(OTHER)
    assert capture.ranking_items() == sorted(
        [
            {"key_sha256": k, "ordinal": 0, "uuids": ["b", "a"]},
            {"key_sha256": k, "ordinal": 1, "uuids": ["a"]},
            {"key_sha256": o, "ordinal": 0, "uuids": []},
        ],
        key=lambda i: (i["key_sha256"], i["ordinal"]),
    )
    assert ("candidate", "a") in capture.read_uuids()
    assert ("candidate", "b") in capture.read_uuids()


def test_no_capture_binds_no_hook():
    with capture_candidates(None):
        assert active_fulltext_ranking() is None


def test_rankings_are_inputs_and_do_not_change_the_universe_digest():
    plain, ranked = CandidateCapture(), CandidateCapture()
    for capture in (plain, ranked):
        capture.record_read("correlation_search", "n1", [["e1", "Ana", 1.0]])
    ranked.record_ranking(fulltext_ranking_key_sha256(KEY), ["e1"])
    assert plain.summary()["universe_sha256"] == ranked.summary()["universe_sha256"]


@pytest.mark.parametrize(
    ("lane", "search_filter", "group_ids", "limit", "digest"),
    [
        (
            "node",
            SearchFilters(),
            ["lme-x"],
            20,
            "ab33be81442e34b1d1461d9824b571ea9e13f47b9e9dc1d9051d00764ec80a6b",
        ),
        (
            "edge",
            SearchFilters(),
            ["lme-x"],
            20,
            "d21dcc3d04df5e4b97c11577218379d6a94a26d78209f37bf5ba22df8b013d00",
        ),
        (
            "edge",
            SearchFilters(edge_uuids=["e1", "e2"]),
            [""],
            10,
            "5b3e70e7f69ac3fc07c2b3743e23aeea7c9140382a532620c16667bd12cf81f2",
        ),
        (
            "node",
            SearchFilters(node_labels=["Person"]),
            None,
            40,
            "0b18d0835c4090201dcaee262ba29b30d9889549082dce587714eb70980fb0f2",
        ),
    ],
)
def test_a_recording_made_on_graphiti_0321_keeps_its_key_digest(
    lane: str,
    search_filter: SearchFilters,
    group_ids: list[str] | None,
    limit: int,
    digest: str,
):
    key = fulltext_ranking_key(lane, "the user's dog", search_filter, group_ids, limit)
    assert fulltext_ranking_key_sha256(key) == digest


def test_the_key_carries_the_null_property_filters_field_graphiti_0321_dumped():
    assert "property_filters" in KEY["filter"]
    assert KEY["filter"]["property_filters"] is None
    without_filter = fulltext_ranking_key("node", "the user's dog", None, ["lme-x"], 20)
    assert without_filter["filter"] is None


def test_the_key_digest_names_every_key_field_and_keeps_no_query_text():
    k = fulltext_ranking_key_sha256(KEY)
    assert len(k) == 64 and "dog" not in k
    for field, value in [("lane", "edge"), ("query", "x"), ("group_ids", ["y"]), ("limit", 2),
                         ("filter", None)]:
        assert fulltext_ranking_key_sha256({**KEY, field: value}) != k


def _observation(capture: CandidateCapture) -> GraphitiObservation:
    observation, _vectors, subjects = build_observation(
        GraphitiRequestLog(), capture, namespace="lme-x", source_episode_uuid="ep1", capture_id="c1"
    )
    if capture.ranking_items():
        assert ("e1", "candidate") in [(s.subject_uuid, s.role) for s in subjects]
    return observation


def test_the_observation_carries_the_rankings_and_no_query_text():
    capture = CandidateCapture()
    capture.record_ranking(fulltext_ranking_key_sha256(KEY), ["e1", "e2"])
    observation = _observation(capture)
    raw = observation.canonical_bytes()
    assert b"dog" not in raw
    parsed = GraphitiObservation.model_validate_json(raw, strict=True)
    assert [(r.ordinal, r.uuids) for r in parsed.fulltext_rankings] == [(0, ["e1", "e2"])]


def test_an_observation_without_rankings_still_parses():
    payload = json.loads(_observation(CandidateCapture()).canonical_bytes())
    payload.pop("fulltext_rankings")
    assert GraphitiObservation.model_validate(payload).fulltext_rankings == []


def _replay(mode: str = "verify") -> ReplayContext:
    capture = CandidateCapture()
    key = fulltext_ranking_key_sha256(KEY)
    capture.record_ranking(key, ["e1"])
    capture.record_ranking(key, ["e2", "e1"])
    return ReplayContext.from_observation(_observation(capture), {}, mode=mode)


def test_a_replay_serves_the_source_rankings_in_order():
    ctx = _replay()
    capture = CandidateCapture()
    with bound_replay_context(ctx), capture_candidates(capture):
        hook = active_fulltext_ranking()
        assert hook is not None
        assert list(hook.ranking("node", KEY)) == ["e1"]
        assert list(hook.ranking("node", KEY)) == ["e2", "e1"]
        with pytest.raises(ReplayMiss):
            hook.ranking("node", KEY)  # a third call the source never made
    assert ctx.misses == 1
    assert ctx.miss_reasons[0].startswith("fulltext:node:")
    assert capture.ranking_items() == []  # a served ranking is not recorded again


def test_an_unheld_ranking_runs_live_when_the_replay_may_pay():
    ctx = _replay(mode="pay")
    with bound_replay_context(ctx), capture_candidates(CandidateCapture()):
        assert active_fulltext_ranking().ranking("edge", OTHER) is None
    assert ctx.misses == 0


def test_a_served_item_the_target_lacks_is_a_divergence():
    ctx = _replay()
    with bound_replay_context(ctx), capture_candidates(CandidateCapture()):
        with pytest.raises(ReplayDiverged) as caught:
            active_fulltext_ranking().unavailable("node", KEY, ["e9"])
    assert caught.value.outcome == "candidates"
    assert ctx.diverged is caught.value


def test_without_a_replay_unavailable_is_a_no_op():
    with capture_candidates(CandidateCapture()):
        active_fulltext_ranking().unavailable("node", KEY, ["e9"])


def test_served_rankings_do_not_count_as_chat_requests():
    ctx = _replay()
    with bound_replay_context(ctx), capture_candidates(CandidateCapture()):
        hook = active_fulltext_ranking()
        hook.ranking("node", KEY)
        hook.ranking("node", KEY)
    assert sum(ctx.ordinals.values()) == 0  # the chat count replay_episode compares
    assert ctx.served_rankings == set(ctx.rankings)


def _run_replay(ctx: ReplayContext, searches: int):
    import asyncio
    from types import SimpleNamespace

    from menhir.services import graphiti_replay as gr

    class Worker:
        async def _process_pending_episode(self, uuid: str) -> None:
            with capture_candidates(CandidateCapture()):
                for _ in range(searches):
                    active_fulltext_ranking().ranking("node", KEY)

        async def _release_replay_failure(self, uuid: str, reason: str) -> None:
            return None

    receipt = SimpleNamespace(result=None)
    prepared = SimpleNamespace(context=ctx, attempts=0, receipt=receipt)
    real = gr.prepare
    gr.prepare = lambda *a, **k: prepared  # type: ignore[assignment]
    try:
        return asyncio.run(gr.replay_episode(
            SimpleNamespace(queue_uuid="q1"), worker=Worker(), target_graph=None,  # type: ignore[arg-type]
            source_sidecar="x", seed=lambda *a: None,
        ))
    finally:
        gr.prepare = real


def test_a_replay_that_skips_a_held_ranking_differs():
    res = _run_replay(_replay(), searches=1)
    assert (res.outcome, res.reason) == ("differs", "fulltext_rankings")
