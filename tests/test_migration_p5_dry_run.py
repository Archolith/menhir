"""#469 Phase 5 proof 7: a migration's dry run refuses an embedding change and prices a chat-model
change as direct."""

from __future__ import annotations

from typing import Any

import pytest

from menhir.domain.graphiti_observation import (
    GraphitiObservation,
    ObservationChatAttempt,
    ObservationVectorRef,
)
from menhir.infrastructure import graphiti_observation_store as observation_store
from menhir.infrastructure.graphiti_prompt_fingerprints import prompt_fingerprint
from menhir.infrastructure.model_prices import strip_snapshot_suffix
from menhir.services import graphiti_replay as svc

D = "d" * 64
NAME = "extract_nodes.extract_message"


def _observation(model: str, vectors: list[Any] | None = None) -> GraphitiObservation:
    return GraphitiObservation(
        namespace="n", source_episode_uuid="q", capture_id="c",
        chat_attempts=[ObservationChatAttempt(
            request_sha256=D, ordinal=0, outcome="ok", prompt_name=NAME,
            response={"model": model, "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 0}},
        )],
        prompt_fingerprints={NAME: prompt_fingerprint(NAME)},
        vectors=vectors or [],
    )


def _estimate(monkeypatch: pytest.MonkeyPatch, observation: GraphitiObservation, **kw: Any) -> dict[str, Any]:
    monkeypatch.setattr(
        observation_store, "read_readonly", lambda *_a, **_k: (observation.canonical_bytes(), {}),
    )
    source = svc.SourceEpisode(namespace="n", queue_uuid="q", twin_uuid="t", queue={},
                               twin_row={"ingest_graphiti_observation_sha256": D})
    return svc.estimate_migration([source], "s.db", **kw)


def test_a_chat_model_change_prices_every_attempt_as_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    got = _estimate(monkeypatch, _observation("gpt-6-luna"), chat_models={"gpt-5-mini"})
    assert got["changed_attempts"] == 1 and got["changed_models"] == ["gpt-6-luna"]
    assert got["changed_prompts"] == [] and got["direct_usd"] == pytest.approx(0.10)


def test_a_dated_alias_answer_is_the_same_model_and_shows_as_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    got = _estimate(monkeypatch, _observation("gpt-6-luna-2026-10-15"), chat_models={"gpt-6-luna"})
    assert got["changed_attempts"] == 0
    assert got["recorded_models"] == {"gpt-6-luna-2026-10-15": 1}


def test_an_embedding_change_refuses_the_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    vector = ObservationVectorRef(
        input_sha256=D, model="text-embedding-3-small", dimensions=1536, vector_sha256=D,
    )
    observation = _observation("gpt-6-luna", [vector])
    with pytest.raises(svc.ReplayRefused, match="embedding model changed"):
        _estimate(monkeypatch, observation, embedding_model="text-embedding-3-large",
                  embedding_dimensions=3072)
    assert _estimate(monkeypatch, observation, embedding_model="text-embedding-3-small",
                     embedding_dimensions=1536)["attempts"] == 1


def test_snapshot_suffix_strip() -> None:
    assert strip_snapshot_suffix("gpt-4o-2024-08-06") == "gpt-4o"
    assert strip_snapshot_suffix("gpt-6-luna") == "gpt-6-luna"


def test_hard_erasures_explain_gaps_from_the_sidecar_journal(tmp_path: Any) -> None:
    import sqlite3

    from menhir.cli.ingest_replay import hard_erasures

    side = tmp_path / "side.db"
    assert hard_erasures(side, "n") == 0  # no journal table
    with sqlite3.connect(side) as conn:
        conn.execute(
            "CREATE TABLE graph_operations (op_id TEXT, operation_kind TEXT, state TEXT, request_json TEXT)"
        )
        conn.executemany("INSERT INTO graph_operations VALUES (?, ?, ?, ?)", [
            ("a", "EXPLICIT_ERASURE", "COMMITTED", '{"caller_namespace": "n"}'),
            ("b", "EXPLICIT_ERASURE", "PREPARED", '{"caller_namespace": "n"}'),
            ("c", "EXPLICIT_ERASURE", "COMMITTED", '{"caller_namespace": "other"}'),
            ("d", "DECAY_DELETE", "COMMITTED", '{"caller_namespace": "n"}'),
        ])
    assert hard_erasures(side, "n") == 1


class _Graph:
    """Answers carry_verbatim's three reads by query shape; records every write."""

    def __init__(self, *, verbatim: list[dict[str, Any]] = (), loose: list[dict[str, Any]] = (),
                 ready: set[str] = frozenset()) -> None:
        self.verbatim, self.loose, self.ready, self.writes = list(verbatim), list(loose), ready, []

    def execute(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "NOT (t)<-[:ADMITTED_ON]-()" in query:
            return [{"turn": t} for t in self.loose]
        if "verbatim_skipped" in query:
            return self.verbatim
        if "processing_state = 'READY'" in query:
            return [{"uuid": u} for u in params["us"] if u in self.ready]
        self.writes.append(params)
        return []


def _verbatim(uuid: str, projection: str, turns: list[dict[str, Any]]) -> dict[str, Any]:
    return {"node": {"uuid": uuid, "extraction_skipped_for": projection}, "turns": turns}


def test_carry_verbatim_waits_for_the_projection_and_carries_loose_turns() -> None:
    source = _Graph(
        verbatim=[
            _verbatim("v1", "p1", [{"turn_id": "t1"}, {"text": "no id"}]),
            _verbatim("v2", "p2", [{"turn_id": "t2"}]),
        ],
        loose=[{"turn_id": "a1", "role": "assistant"}],
    )
    target = _Graph(ready={"p1"})  # p2's episode did not migrate (a stopped namespace)
    assert svc.carry_verbatim(source, target, "ns") == 2
    loose_write, node_write = target.writes
    assert loose_write == {"turns": [{"turn_id": "a1", "role": "assistant"}]}
    assert node_write == {"rows": [{"node": {"uuid": "v1", "extraction_skipped_for": "p1"},
                                    "turns": [{"turn_id": "t1"}]}]}
    # The resume carries v2 once p2 is READY.
    target.ready, target.writes = {"p1", "p2"}, []
    assert svc.carry_verbatim(source, target, "ns") == 3
    assert [r["node"]["uuid"] for r in target.writes[1]["rows"]] == ["v1", "v2"]


def test_carry_verbatim_with_nothing_to_carry_writes_nothing() -> None:
    target = _Graph()
    assert svc.carry_verbatim(_Graph(), target, "ns") == 0
    assert target.writes == []
