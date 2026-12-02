"""Source-memory embedding repair against a REAL Neo4j (online).

Run with:  pytest --run-online tests/test_source_embedding_repair_live.py
"""

from __future__ import annotations

import asyncio
from hashlib import sha256
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.core.backend_runtime_admin_ops import RuntimeProviderAdminOpsMixin
from menhir.infrastructure.episode_repository import EpisodeRepository
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.memory_queries import MemoryQueryRepository
from menhir.services.enrichment_steps import embed_episode_content
from menhir.services.source_embedding_repair import repair_source_embeddings

pytestmark = [pytest.mark.online]


def _episode(graph: Any, uuid: str, state: str, content: str | None = None) -> None:
    EpisodeRepository(graph).create_pending_episode(
        episode_uuid=uuid, name=f"name-{uuid}", content=content or f"note {uuid}",
        session_id="sess-1", user_id="user-1", source="claude-code", source_confidence=0.9,
        namespace="default",
    )
    graph.execute("MATCH (n:Episodic {uuid: $u}) SET n.processing_state = $s",
                  params={"u": uuid, "s": state})


def _stamp(graph: Any, uuid: str) -> tuple[Any, Any]:
    row = graph.execute("MATCH (n:Episodic {uuid: $u}) RETURN n.content_embedding AS e, "
                        "n.content_embedding_model AS m", params={"u": uuid})[0]
    return row["e"], row["m"]


def test_listing_ready_only_selects_finished_unembedded_episodes(test_neo4j_repo: Any) -> None:
    graph = test_neo4j_repo
    for uuid, state in (("r-ready", "READY"), ("r-pending", "PENDING"), ("r-enriching", "ENRICHING"),
                        ("r-failed", "FAILED")):
        _episode(graph, uuid, state)
    _episode(graph, "r-done", "READY")
    EpisodeRepository(graph).set_episode_content_embedding("r-done", [1.0, 0.0], "m-1")
    repo = EpisodeRepository(graph)
    ready = {r["uuid"] for r in repo.list_episodes_missing_content_embedding(None, 50, ready_only=True)}
    every = {r["uuid"] for r in repo.list_episodes_missing_content_embedding(None, 50)}
    settled = {r["uuid"] for r in repo.list_episodes_missing_content_embedding(None, 50, settled_only=True)}
    assert ready == {"r-ready"}
    # A FAILED episode is source-recallable (#662), so it is listed for embedding too.
    assert settled == {"r-ready", "r-failed"}
    assert every == {"r-ready", "r-pending", "r-enriching", "r-failed"}


def test_write_is_refused_when_content_no_longer_matches(test_neo4j_repo: Any) -> None:
    graph = test_neo4j_repo
    _episode(graph, "c-1", "READY", content="original text")
    repo = EpisodeRepository(graph)
    assert repo.set_episode_content_embedding("c-1", [1.0], "m-1", expected_content="other") is False
    assert _stamp(graph, "c-1") == (None, None)
    assert repo.set_episode_content_embedding("c-1", [1.0], "m-1", expected_content="original text")
    assert _stamp(graph, "c-1") == ([1.0], "m-1")


def test_pre_receipt_vector_writer_invalidates_the_receipt(test_neo4j_repo: Any) -> None:
    from menhir.infrastructure.ingest_receipt_inventory import read_receipt_inventory

    graph = test_neo4j_repo
    _episode(graph, "old-writer", "READY", content="receipted text")
    repo = EpisodeRepository(graph)
    assert repo.set_episode_content_embedding(
        "old-writer", [1.0, 0.0], "m-1",
        expected_content="receipted text",
        embedding_input_sha256=sha256(b"receipted text").hexdigest(),
    )
    row = graph.execute(
        "MATCH (n:Episodic {uuid: 'old-writer'}) "
        "RETURN n.ingest_embedding_input_at = n.content_embedding_at AS bound"
    )[0]
    assert row["bound"] is True

    def counts() -> Any:
        return read_receipt_inventory(graph, ["default"]).by_namespace["default"]

    assert counts().source_memory_vector_receipts == 1
    # The SET that a Menhir release older than the receipts runs: it replaces the vector
    # and its write time and leaves the receipt fields alone.
    graph.execute(
        "MATCH (n:Episodic {uuid: 'old-writer'}) "
        "SET n.content_embedding = [0.0, 1.0], n.content_embedding_model = 'old-model', "
        "n.content_embedding_at = datetime()"
    )
    stale = counts()
    assert stale.source_memory_vectors == 1
    assert stale.source_memory_vector_receipts == 0


def test_exporter_keys_namespaces_like_the_erasure_fence(test_neo4j_repo: Any) -> None:
    from menhir.infrastructure.ingest_receipt_inventory import read_receipt_inventory

    graph = test_neo4j_repo
    _episode(graph, "padded", "READY", content="padded text")
    graph.execute("MATCH (n:Episodic {uuid: 'padded'}) SET n.namespace = '  spaced  '")
    counted = read_receipt_inventory(graph, ["spaced"]).by_namespace["spaced"]
    assert counted is not None and counted.queue_episodes == 1

    # The fence keys the same episode as 'spaced', so an erase there withholds it.
    graph.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: 'spaced'}) "
        "ON CREATE SET f.generation = 0, f.created_at = datetime(), f.erasure_epoch = 0 "
        "SET f.erasing_ops = ['erase-in-flight']"
    )
    assert read_receipt_inventory(graph, ["spaced"]).by_namespace["spaced"] is None


def test_embedding_write_is_refused_while_its_namespace_is_erasing(
    test_neo4j_repo: Any,
) -> None:
    graph = test_neo4j_repo
    _episode(graph, "fenced", "READY", content="fenced text")
    repo = EpisodeRepository(graph)

    def write() -> bool:
        return repo.set_episode_content_embedding(
            "fenced", [1.0, 0.0], "m-1",
            expected_content="fenced text",
            embedding_input_sha256=sha256(b"fenced text").hexdigest(),
        )

    # The episode is neither marked nor erased, so only the fence's erasing_ops refuses it.
    graph.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: 'default'}) "
        "ON CREATE SET f.generation = 0, f.created_at = datetime(), f.erasure_epoch = 0 "
        "SET f.erasing_ops = ['erase-in-flight']"
    )
    assert write() is False
    assert _stamp(graph, "fenced") == (None, None)

    graph.execute(
        "MATCH (f:EvidenceNamespaceFence {namespace_key: 'default'}) SET f.erasing_ops = []"
    )
    assert write() is True
    assert _stamp(graph, "fenced") == ([1.0, 0.0], "m-1")


def test_worker_receipts_follow_artifact_writes_and_erasure(test_neo4j_repo: Any) -> None:
    graph = test_neo4j_repo
    adapter = MemoryGraphAdapter(graph)
    repo = EpisodeRepository(graph)
    episode = {
        "episode_uuid": "receipt-episode", "name": "receipt", "content": "original text",
        "session_id": "session", "user_id": "user", "source": "user", "source_confidence": 0.9,
    }

    def read() -> dict[str, Any]:
        return graph.execute(
            "MATCH (n:Episodic {uuid: $u}) RETURN properties(n) AS props",
            params={"u": episode["episode_uuid"]},
        )[0]["props"]

    repo.create_pending_episode(**episode)
    assert read()["ingest_source_capture_version"] == 1
    repo.create_pending_episode(**{**episode, "content": "retry must preserve original"})
    assert read()["content"] == "original text"

    calls = []

    async def embed(text: str) -> list[float]:
        calls.append(text)
        return [0.5, 0.5]

    ctx = SimpleNamespace(
        claimed={"content": episode["content"]},
        episode_uuid=episode["episode_uuid"],
        graph_adapter=adapter,
        graphiti_client=SimpleNamespace(embed_query=embed, embedder_ref=SimpleNamespace(model="m")),
    )
    asyncio.run(embed_episode_content(ctx))
    asyncio.run(embed_episode_content(ctx))
    assert calls == ["original text"]
    state = read()
    assert state["content_embedding"] == [0.5, 0.5]
    assert state["content_embedding_model"] == "m"
    assert state["ingest_embedding_input_version"] == 1
    assert state["ingest_embedding_input_sha256"] == sha256(b"original text").hexdigest()

    assert not repo.set_episode_content_embedding(
        episode["episode_uuid"], [0.0, 0.0], "m",
        expected_content="different text", embedding_input_sha256=sha256(b"different text").hexdigest(),
    )
    assert read()["ingest_embedding_input_sha256"] == state["ingest_embedding_input_sha256"]
    assert repo.set_episode_content_embedding(episode["episode_uuid"], [1.0, 0.0], "repair-model")
    assert "ingest_embedding_input_sha256" not in read()
    assert "ingest_embedding_input_version" not in read()
    asyncio.run(embed_episode_content(ctx))
    assert "ingest_embedding_input_sha256" in read()

    async def embed_across_erasure(_text: str) -> list[float]:
        await asyncio.to_thread(
            MemoryQueryRepository(graph).delete_memory_with_scalar_cascade,
            episode["episode_uuid"],
            operation_id="receipt-erase",
        )
        return [0.2, 0.8]

    # The model can finish after erasure. Its late vector must not land on the tombstone.
    ctx.graphiti_client.embedder_ref.model = "new-model"
    ctx.graphiti_client.embed_query = embed_across_erasure
    asyncio.run(embed_episode_content(ctx))
    tombstone = read()
    assert tombstone["processing_substage"] == "deleted_by_user"
    assert not {"content", "content_embedding", "ingest_source_capture_version",
                "ingest_embedding_input_version", "ingest_embedding_input_sha256"} & tombstone.keys()
    assert not repo.set_episode_content_embedding(episode["episode_uuid"], [1.0, 0.0], "m")

    graph.execute(
        "CREATE (:Episodic {uuid: 'receipt-twin', content: 'twin text', valid_at: datetime()})"
    )
    assert not repo.set_episode_content_embedding(
        "receipt-twin", [1.0, 0.0], "m",
        expected_content="twin text", embedding_input_sha256=sha256(b"twin text").hexdigest(),
    )


def test_repair_job_end_to_end_including_an_edit_during_the_embed(
    test_neo4j_repo: Any, monkeypatch: Any,
) -> None:
    graph = test_neo4j_repo
    # The status compares against the size the configured embedder produces (the live query
    # vector's size), resolved from settings; these vectors are 2-d.
    monkeypatch.setattr(
        "menhir.infrastructure.embedding_dimensions.expected_graphiti_embedding_dimension",
        lambda settings: 2,
    )
    adapter = MemoryGraphAdapter(graph)
    _episode(graph, "e-ready", "READY", content="ready text")
    _episode(graph, "e-edited", "READY", content="before edit")
    _episode(graph, "e-pending", "PENDING", content="pending text")

    class StatusBackend(RuntimeProviderAdminOpsMixin):
        built = SimpleNamespace(
            graph_adapter=adapter,
            settings=SimpleNamespace(),
            graphiti_client=SimpleNamespace(embedder_ref=SimpleNamespace(
                config=SimpleNamespace(embedding_model="m-1", embedding_dim=2),
            )),
        )
        _off_loop = staticmethod(asyncio.to_thread)

    backend = StatusBackend()
    before = asyncio.run(backend.fetch_episode_processing("e-ready"))
    assert before["processing_state"] == "READY"
    assert before["source_search_status"] == "PENDING"

    async def embed(text: str) -> list[float]:
        if text == "before edit":  # the episode changes while its vector is being computed
            graph.execute("MATCH (n:Episodic {uuid: 'e-edited'}) SET n.content = 'after edit'")
        return [float(len(text)), 1.0]

    result = asyncio.run(repair_source_embeddings(adapter, embed=embed, model_name=lambda: "m-1"))
    assert _stamp(graph, "e-ready") == ([10.0, 1.0], "m-1")
    after = asyncio.run(backend.fetch_episode_processing("e-ready"))
    assert after["processing_state"] == "READY"
    assert after["source_search_status"] == "READY"
    assert [row["uuid"] for row in adapter.search_episode_embeddings(
        [10.0, 1.0], model="m-1", namespace="default",
    )] == ["e-ready"]
    assert _stamp(graph, "e-edited") == (None, None)      # stale vector refused
    assert _stamp(graph, "e-pending") == (None, None)     # still owned by the ingest step
    assert result["written"] == 1 and result["skipped"] == 1
    # The edited episode is picked up with its new text on the next run.
    asyncio.run(repair_source_embeddings(adapter, embed=embed, model_name=lambda: "m-1"))
    assert _stamp(graph, "e-edited") == ([10.0, 1.0], "m-1")


def test_listing_skips_repeat_failures_until_cooldown(test_neo4j_repo: Any) -> None:
    """#921: an episode at the failure limit is skipped, and listed again after the cooldown."""
    graph = test_neo4j_repo
    for uuid in ("f-fresh", "f-recent", "f-old", "f-under"):
        _episode(graph, uuid, "READY")
    repo = EpisodeRepository(graph)
    for _ in range(3):
        repo.record_source_embedding_failures(["f-recent", "f-old"])
    repo.record_source_embedding_failures(["f-under"])
    graph.execute("MATCH (n:Episodic {uuid: 'f-old'}) "
                  "SET n.source_embedding_last_failed_at = datetime() - duration('P8D')")
    listed = {r["uuid"] for r in repo.list_episodes_missing_content_embedding(None, 50, max_failures=3)}
    assert {"f-fresh", "f-old", "f-under"} <= listed
    assert "f-recent" not in listed
    repo.set_episode_content_embedding("f-recent", [1.0], "m-1")
    row = graph.execute("MATCH (n:Episodic {uuid: 'f-recent'}) "
                        "RETURN n.source_embedding_failures AS c", params={})[0]
    assert row["c"] is None


def test_record_failures_returns_episodes_at_or_past_the_limit(test_neo4j_repo: Any) -> None:
    """#1009: the uuids that reached the limit come back, including a re-exclusion past it."""
    graph = test_neo4j_repo
    for uuid in ("x-a", "x-b", "x-under"):
        _episode(graph, uuid, "READY")
    repo = EpisodeRepository(graph)
    crossed = [repo.record_source_embedding_failures(["x-a", "x-b"], 3) for _ in range(3)]
    assert crossed[0] == {} and crossed[1] == {}
    assert crossed[2] == {"x-a": 3, "x-b": 3}
    assert repo.record_source_embedding_failures(["x-under"], 3) == {}
    assert repo.record_source_embedding_failures(["x-a"], 3) == {"x-a": 4}  # after cooldown
    assert repo.record_source_embedding_failures(["x-b"]) == {}  # no limit: nothing reported


def _coverage(graph: Any, namespaces: list[str], model: str | None = "m-1") -> Any:
    from menhir.infrastructure.ingest_receipt_inventory import read_snapshot_receipts

    return read_snapshot_receipts(
        graph, namespaces, max_embedding_failures=3, embedding_model=model
    )[1]


def test_snapshot_coverage_classifies_each_source_vector(test_neo4j_repo: Any) -> None:
    graph = test_neo4j_repo
    repo = EpisodeRepository(graph)
    for uuid, state in (
        ("v-complete", "READY"), ("v-legacy", "READY"), ("v-replaced", "READY"),
        ("v-missing", "FAILED"), ("v-pending", "PENDING"), ("v-failed", "READY"),
        ("v-blank", "READY"), ("v-projection", "READY"),
    ):
        _episode(graph, uuid, state, content=f"text {uuid}")
    for uuid in ("v-complete", "v-replaced"):
        assert repo.set_episode_content_embedding(
            uuid, [1.0, 0.0], "m-1", expected_content=f"text {uuid}",
            embedding_input_sha256=sha256(f"text {uuid}".encode()).hexdigest(),
        )
    assert repo.set_episode_content_embedding("v-legacy", [1.0, 0.0], "m-1")
    graph.execute(
        """
        MATCH (r:Episodic {uuid: 'v-replaced'}), (f:Episodic {uuid: 'v-failed'}),
              (b:Episodic {uuid: 'v-blank'}), (p:Episodic {uuid: 'v-projection'})
        SET r.content_embedding = [0.0, 1.0], r.content_embedding_at = datetime(),
            f.source_embedding_failures = 3, b.content = '   ', p.is_evidence_projection = true
        """
    )
    coverage = _coverage(graph, ["default"])
    # Blank content and evidence projections are outside the population the repair embeds.
    assert coverage.expected == 6
    assert coverage.outcomes == {"complete": 1, "unknown": 2, "stale": 2, "failed": 1}
    assert coverage.basis == "observed_snapshot"
    assert not coverage.usable


def test_snapshot_coverage_is_withheld_while_any_namespace_is_erasing(
    test_neo4j_repo: Any,
) -> None:
    graph = test_neo4j_repo
    repo = EpisodeRepository(graph)
    _episode(graph, "w-1", "READY", content="withheld text")
    assert repo.set_episode_content_embedding(
        "w-1", [1.0], "m-1", expected_content="withheld text",
        embedding_input_sha256=sha256(b"withheld text").hexdigest(),
    )
    full = _coverage(graph, ["default", "quiet"])
    assert full.outcomes == {"complete": 1} and full.usable
    graph.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: 'quiet'}) "
        "SET f.erasing_ops = ['erase-in-flight']"
    )
    assert _coverage(graph, ["default", "quiet"]) is None


def test_snapshot_coverage_counts_only_the_expected_models_vectors(test_neo4j_repo: Any) -> None:
    # A half-migrated snapshot: both vectors carry current receipts, one from the old model.
    graph = test_neo4j_repo
    repo = EpisodeRepository(graph)
    for uuid, model in (("mm-new", "m-2"), ("mm-old", "m-1"), ("mm-legacy", "m-1")):
        _episode(graph, uuid, "READY", content=f"text {uuid}")
        if uuid == "mm-legacy":
            assert repo.set_episode_content_embedding(uuid, [1.0], model)
            continue
        assert repo.set_episode_content_embedding(
            uuid, [1.0], model, expected_content=f"text {uuid}",
            embedding_input_sha256=sha256(f"text {uuid}".encode()).hexdigest(),
        )
    coverage = _coverage(graph, ["default"], model="m-2")
    assert coverage.outcomes == {"complete": 1, "stale": 2}
    assert not coverage.usable
    # No resolved embedder: no unit can be called complete.
    assert _coverage(graph, ["default"], model=None) is None


def test_snapshot_coverage_keys_namespaces_like_the_erasure_fence(test_neo4j_repo: Any) -> None:
    # '' and missing are the default silo, as the fence keys them; other namespaces stay out.
    graph = test_neo4j_repo
    for uuid in ("ns-default", "ns-blank", "ns-missing", "ns-other"):
        _episode(graph, uuid, "READY", content=f"text {uuid}")
    graph.execute(
        """
        MATCH (b:Episodic {uuid: 'ns-blank'}), (m:Episodic {uuid: 'ns-missing'}),
              (o:Episodic {uuid: 'ns-other'})
        SET b.namespace = '', b.group_id = '', o.namespace = 'other', o.group_id = 'other'
        REMOVE m.namespace, m.group_id
        """
    )
    assert _coverage(graph, ["default"]).expected == 3
    assert _coverage(graph, ["other"]).expected == 1
    # Erasing the default silo withholds coverage for all three spellings.
    graph.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: 'default'}) "
        "SET f.erasing_ops = ['erase-in-flight']"
    )
    assert _coverage(graph, ["default"]) is None
