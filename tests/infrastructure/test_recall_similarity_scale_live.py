"""Live proof that recall cosine similarity is on the (1+cos)/2 scale on both engines.

Same four assertion and episode rows produce the same scores and order on Neo4j and
FalkorDB, and a row with another vector size is left out on both.
"""

from __future__ import annotations

import logging
import uuid as uuidlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from menhir.config.settings_model import MemorySettings
from menhir.domain.retrieval_tuning import RetrievalTuningConfig
from menhir.domain.typed_assertion import TypedAssertion
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.memory_queries_candidate import CandidateHydrationMixin
from menhir.infrastructure.memory_queries_episode_search import (
    EpisodeEmbeddingSearchMixin,
)
from menhir.services.recall_service import RecallService
from menhir.services.scoring_service import ScoringService

pytestmark = [pytest.mark.online]

_SCORES = {
    "identical": 1.0,
    "mid": 0.75,
    "orthogonal": 0.5,
    "opposite": 0.0,
}
_VECTORS = {
    "identical": [1.0, 0.0],
    "mid": [0.5, 0.8660254],
    "orthogonal": [0.0, 1.0],
    "opposite": [-1.0, 0.0],
}
_MIXED = "mixed"
_MIXED_VECTOR = [1.0, 0.0, 0.0]
_VALID_AT = "2020-01-01T00:00:00+00:00"
_CREATED_AT = "2026-01-01T00:00:00+00:00"
# Recall gate probes: raw cos 0.5 -> converted 0.75 (kept), raw 0.2 -> converted 0.6 (dropped).
_GATE_ROWS = [("mid", [0.5, 0.8660254]), ("low", [0.2, 0.9797959])]


@pytest.fixture(params=["neo4j", "falkor"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "recall-similarity.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _rows(*, mixed: bool) -> list[tuple[str, list[float]]]:
    rows = list(_VECTORS.items())
    if mixed:
        rows.append((_MIXED, _MIXED_VECTOR))
    return rows


def _recording_proxy(original: Any, name: str, calls: list[str]) -> Any:
    def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append(name)
        return original(self, *args, **kwargs)

    return wrapper


def _patch_mixed_dim_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    for cls, name in (
        (CandidateHydrationMixin, "_search_assertion_embeddings_mixed_dim_native"),
        (EpisodeEmbeddingSearchMixin, "_search_episode_embeddings_mixed_dim_native"),
    ):
        original = getattr(cls, name)
        monkeypatch.setattr(cls, name, _recording_proxy(original, name, calls))
    return calls


def _write_assertions(
    store: Any, adapter: MemoryGraphAdapter, ns: str, *, mixed: bool,
    rows: list[tuple[str, list[float]]] | None = None,
) -> dict[str, str]:
    tag = uuidlib.uuid4().hex[:8]
    entity = f"assertion-entity-{tag}"
    episode = f"assertion-episode-{tag}"
    store.execute(
        "CREATE (:Entity {uuid: $e, name: $e, namespace: $ns, group_id: $ns}), "
        "(:Episodic {uuid: $ep, namespace: $ns, group_id: $ns})",
        params={"e": entity, "ep": episode, "ns": ns},
    )
    ids: dict[str, str] = {}
    for index, (name, vector) in enumerate(rows if rows is not None else _rows(mixed=mixed)):
        span = f"assertion {name} in {ns}"
        recorded = adapter.record_typed_assertion(
            TypedAssertion(
                subject_uuid=entity,
                subject_display=f"subject {name}",
                attribute=name,
                scope="",
                value_kind="count",
                unit="",
                operation="absolute",
                value=index + 1,
                stated_span=span,
                span_start=index * 100,
                span_end=index * 100 + len(span),
                episode_uuid=episode,
                valid_at=_VALID_AT,
                learned_at=_VALID_AT,
                evidence_tier="agent",
                perceiver_version="v1",
                namespace=ns,
                name_embedding=vector,
                embed_version="test-emb",
            ),
            read_epoch=0,
        )
        assert recorded["created"] and not recorded["binding_pending"]
        ids[name] = recorded["assertion_id"]
    return ids


def _write_episodes(store: Any, ns: str, *, mixed: bool) -> dict[str, str]:
    tag = uuidlib.uuid4().hex[:8]
    ids: dict[str, str] = {}
    for name, vector in _rows(mixed=mixed):
        uuid = f"episode-{name}-{tag}"
        store.execute(
            "CREATE (:Episodic {uuid: $u, content: $content, source: 'chat', "
            "namespace: $ns, group_id: $ns, scope: 'SESSION', processing_state: 'READY', "
            "content_embedding: $v, content_embedding_model: 'test-emb', created_at: $created})",
            params={
                "u": uuid,
                "content": f"episode {name} in {ns}",
                "ns": ns,
                "v": vector,
                "created": _CREATED_AT,
            },
        )
        ids[name] = uuid
    return ids


def _assert_scores(
    rows: list[dict[str, object]], id_key: str, ids: dict[str, str], *, mixed: bool
) -> None:
    assert [row[id_key] for row in rows] == [ids[name] for name in _SCORES]
    for row, name in zip(rows, _SCORES, strict=True):
        assert row["cosine"] == pytest.approx(_SCORES[name], abs=1e-6)
    if mixed:
        assert ids[_MIXED] not in {row[id_key] for row in rows}


def test_recall_similarity_is_on_the_one_plus_cos_scale(
    store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _patch_mixed_dim_calls(monkeypatch)
    backend = build_graph_backend(store)
    adapter = MemoryGraphAdapter(store)
    adapter.activate_scalar_state()

    # Clean namespace first: mixed rows do not exist yet, so both engines run the engine query.
    clean_ns = f"clean-{uuidlib.uuid4().hex[:8]}"
    clean_assertions = _write_assertions(store, adapter, clean_ns, mixed=False)
    clean_episodes = _write_episodes(store, clean_ns, mixed=False)
    clean_assertion_hits = backend.search_assertion_embeddings(
        [1.0, 0.0], limit=10, namespaces=[clean_ns]
    )
    clean_episode_hits = backend.search_episode_embeddings(
        [1.0, 0.0], limit=10, namespace=clean_ns, model="test-emb"
    )
    _assert_scores(clean_assertion_hits, "assertion_id", clean_assertions, mixed=False)
    _assert_scores(clean_episode_hits, "uuid", clean_episodes, mixed=False)
    assert calls == []

    # Mixed namespace: FalkorDB assertion search falls back to Python scoring; the other searches
    # filter the row out by size in the query.
    mixed_ns = f"mixed-{uuidlib.uuid4().hex[:8]}"
    mixed_assertions = _write_assertions(store, adapter, mixed_ns, mixed=True)
    mixed_episodes = _write_episodes(store, mixed_ns, mixed=True)
    calls.clear()
    mixed_assertion_hits = backend.search_assertion_embeddings(
        [1.0, 0.0], limit=10, namespaces=[mixed_ns]
    )
    mixed_episode_hits = backend.search_episode_embeddings(
        [1.0, 0.0], limit=10, namespace=mixed_ns, model="test-emb"
    )
    _assert_scores(mixed_assertion_hits, "assertion_id", mixed_assertions, mixed=True)
    _assert_scores(mixed_episode_hits, "uuid", mixed_episodes, mixed=True)
    expected_calls = (
        ["_search_assertion_embeddings_mixed_dim_native"]
        if backend.name == "falkor"
        else []
    )
    assert calls == expected_calls


@pytest.mark.asyncio
async def test_recall_gate_reads_the_one_plus_cos_scale_on_both_engines(
    store: Any,
    stub_graphiti_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter = MemoryGraphAdapter(store)
    adapter.activate_scalar_state()
    ns = f"recall-gate-{uuidlib.uuid4().hex[:8]}"
    assertions = _write_assertions(store, adapter, ns, mixed=False, rows=_GATE_ROWS)

    async def _embed(_query: str) -> list[float]:
        return [1.0, 0.0]

    monkeypatch.setattr(stub_graphiti_client, "embed_query", _embed)
    min_similarity = MemorySettings().personal_memory_scalar_verdict_min_similarity
    assert min_similarity == 0.675
    tuning = RetrievalTuningConfig(
        scalar_observation_recall="gated", scalar_verdict_min_similarity=min_similarity
    )
    service = RecallService(
        graphiti_client=stub_graphiti_client,
        graph_adapter=MemoryGraphAdapter(store),
        scoring_service=ScoringService(),
        scalar_view_authority_enabled=True,
    )
    # First-person query keeps the subject-gated authority path off our observations; the stub's
    # entity search already returns empty without touching graph indexes.
    query = "how many do I have"
    with caplog.at_level(logging.INFO, logger="menhir.services.recall_pipeline"):
        result = await service.recall(query, namespace=ns, tuning=tuning)

    returned = {row.uuid for row in result.results}
    assert assertions["mid"] in returned
    assert assertions["low"] not in returned
    note = result.note or ""
    assert "Scalar observation lane failed" not in note
    assert "Scalar authority lane failed" not in note
    lane_logs = [
        record.getMessage()
        for record in caplog.records
        if record.name == "menhir.services.recall_pipeline"
    ]
    assert not any(
        "observation injection failed" in message
        or "observation injection skipped" in message
        for message in lane_logs
    )
