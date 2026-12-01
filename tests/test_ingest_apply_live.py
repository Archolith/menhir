"""``menhir ingest-apply`` embeddings repair against a REAL Neo4j (online).

Run with:  pytest --run-online tests/test_ingest_apply_live.py
"""

from __future__ import annotations

import asyncio
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.episode_repository import EpisodeRepository
from menhir.infrastructure.ingest_apply_runs import IngestApplyRunStore
from menhir.services import ingest_apply as svc

pytestmark = [pytest.mark.online]

MODEL = "m-1"
SNAP: dict[str, Any] = {
    "generation": "g-1",
    "dataset_sha256": "d" * 64,
    "database": "neo4j",
    "store_id": "live-store",
    "store_created": "2026-01-01T00:00:00Z",
}


def _episode(
    graph: Any, uuid: str, state: str = "READY", namespace: str = "default",
    content: str | None = None,
) -> str:
    text = content or f"note {uuid}"
    EpisodeRepository(graph).create_pending_episode(
        episode_uuid=uuid, name=f"name-{uuid}", content=text,
        session_id="sess-1", user_id="user-1", source="claude-code", source_confidence=0.9,
        namespace=namespace,
    )
    graph.execute("MATCH (n:Episodic {uuid: $u}) SET n.processing_state = $s",
                  params={"u": uuid, "s": state})
    return text


def _receipted_vector(graph: Any, uuid: str, content: str, model: str) -> None:
    assert EpisodeRepository(graph).set_episode_content_embedding(
        uuid, [1.0, 0.0], model, expected_content=content,
        embedding_input_sha256=sha256(content.encode()).hexdigest(),
    )


def _stamp(graph: Any, uuid: str) -> tuple[Any, Any, Any]:
    row = graph.execute(
        "MATCH (n:Episodic {uuid: $u}) RETURN n.content_embedding AS e, "
        "n.content_embedding_model AS m, toString(n.content_embedding_at) AS at",
        params={"u": uuid},
    )[0]
    return row["e"], row["m"], row["at"]


def _fence(graph: Any, namespace: str, ops: list[str]) -> None:
    graph.execute(
        "MERGE (f:EvidenceNamespaceFence {namespace_key: $ns}) "
        "ON CREATE SET f.generation = 0, f.created_at = datetime(), f.erasure_epoch = 0 "
        "SET f.erasing_ops = $ops",
        params={"ns": namespace, "ops": ops},
    )


def _listed(repo: EpisodeRepository, namespaces: list[str], **kwargs: Any) -> list[str]:
    return [str(r["uuid"]) for r in repo.list_episodes_needing_reembed(
        namespaces, model=MODEL, **kwargs)]


def test_listing_selects_stale_missing_and_receiptless_vectors_only(
    test_neo4j_repo: Any,
) -> None:
    graph = test_neo4j_repo
    repo = EpisodeRepository(graph)
    _episode(graph, "l-none")
    old = _episode(graph, "l-oldmodel")
    _receipted_vector(graph, "l-oldmodel", old, "m-0")
    _episode(graph, "l-legacy")
    assert repo.set_episode_content_embedding("l-legacy", [1.0, 0.0], MODEL)  # no receipt
    cur = _episode(graph, "l-current")
    _receipted_vector(graph, "l-current", cur, MODEL)
    _episode(graph, "l-failed", state="FAILED")
    _episode(graph, "l-proj")
    graph.execute("MATCH (n:Episodic {uuid: 'l-proj'}) SET n.is_evidence_projection = true")
    _episode(graph, "l-erased")
    graph.execute("MATCH (n:Episodic {uuid: 'l-erased'}) SET n.erased_at = datetime()")
    _episode(graph, "l-other", namespace="other")
    _episode(graph, "l-pending", state="PENDING")

    assert _listed(repo, ["default"]) == ["l-failed", "l-legacy", "l-none", "l-oldmodel"]
    assert _listed(repo, ["other"]) == ["l-other"]
    assert _listed(repo, ["default", "other"]) == [
        "l-failed", "l-legacy", "l-none", "l-oldmodel", "l-other",
    ]

    rows = {r["uuid"]: r for r in repo.list_episodes_needing_reembed(["default"], model=MODEL)}
    assert rows["l-none"]["content_embedding_at"] is None
    assert rows["l-oldmodel"]["content_embedding_at"] == _stamp(graph, "l-oldmodel")[2]
    assert rows["l-none"]["namespace"] == "default"
    assert rows["l-none"]["content"] == "note l-none"

    # PENDING rows are not listed but are what scope_state counts as in flight.
    state = repo.reembed_scope_state(["default", "other", "empty"])
    assert state["default"] == {"erasing": 0, "in_flight": 1}
    assert state["other"] == {"erasing": 0, "in_flight": 0}
    assert state["empty"] == {"erasing": 0, "in_flight": 0}
    _fence(graph, "other", ["op-1"])
    assert repo.reembed_scope_state(["other"])["other"]["erasing"] == 1


def test_listing_uuid_and_cursor_filters_and_ordering(test_neo4j_repo: Any) -> None:
    graph = test_neo4j_repo
    repo = EpisodeRepository(graph)
    for uuid in ("f-3", "f-1", "f-4", "f-2"):
        _episode(graph, uuid)
    done = _episode(graph, "f-5")
    _receipted_vector(graph, "f-5", done, MODEL)

    assert _listed(repo, ["default"]) == ["f-1", "f-2", "f-3", "f-4"]
    assert _listed(repo, ["default"], uuids=["f-4", "f-2", "f-5", "nope"]) == ["f-2", "f-4"]
    assert _listed(repo, ["default"], after_uuid="f-2") == ["f-3", "f-4"]
    assert _listed(repo, ["default"], after_uuid="f-2", uuids=["f-1", "f-3"]) == ["f-3"]
    assert _listed(repo, ["default"], limit=2) == ["f-1", "f-2"]
    assert _listed(repo, ["default"], uuids=[]) == []
    with pytest.raises(ValueError):
        repo.list_episodes_needing_reembed(["default"], model="")


def test_write_conditioned_on_the_listed_vector_timestamp(test_neo4j_repo: Any) -> None:
    graph = test_neo4j_repo
    repo = EpisodeRepository(graph)
    content = _episode(graph, "cas-1")

    def write(vector: list[float], expected: Any) -> bool:
        return repo.set_episode_content_embedding(
            "cas-1", vector, MODEL, expected_content=content,
            embedding_input_sha256=sha256(content.encode()).hexdigest(),
            expected_embedding_at=expected,
        )

    # No vector yet: only None matches, a made-up timestamp does not.
    assert write([7.0, 7.0], "2020-01-01T00:00:00Z") is False
    assert _stamp(graph, "cas-1")[0] is None
    # An old-model vector gives the listing something to carry.
    _receipted_vector(graph, "cas-1", content, "m-0")
    listed = repo.list_episodes_needing_reembed(["default"], model=MODEL)
    assert [r["uuid"] for r in listed] == ["cas-1"]
    stale_at = listed[0]["content_embedding_at"]
    assert stale_at == _stamp(graph, "cas-1")[2]

    # None now means "expected no vector", which is false: refused, vector unchanged.
    assert write([2.0, 2.0], None) is False
    assert _stamp(graph, "cas-1")[:2] == ([1.0, 0.0], "m-0")

    assert write([2.0, 0.0], stale_at) is True
    after_first = _stamp(graph, "cas-1")
    assert after_first[:2] == ([2.0, 0.0], MODEL) and after_first[2] != stale_at

    # Another writer replaced the vector after the listing: the stale expectation refuses.
    assert write([3.0, 0.0], stale_at) is False
    assert _stamp(graph, "cas-1") == after_first
    assert write([4.0, 0.0], after_first[2]) is True
    assert _stamp(graph, "cas-1")[0] == [4.0, 0.0]


def test_none_expectation_writes_only_when_no_vector_exists(test_neo4j_repo: Any) -> None:
    graph = test_neo4j_repo
    repo = EpisodeRepository(graph)
    content = _episode(graph, "none-1")
    assert repo.set_episode_content_embedding(
        "none-1", [1.0, 0.0], MODEL, expected_content=content,
        embedding_input_sha256=sha256(content.encode()).hexdigest(),
        expected_embedding_at=None,
    ) is True
    first = _stamp(graph, "none-1")
    assert first[0] == [1.0, 0.0] and first[2] is not None
    assert repo.set_episode_content_embedding(
        "none-1", [5.0, 5.0], MODEL, expected_content=content,
        embedding_input_sha256=sha256(content.encode()).hexdigest(),
        expected_embedding_at=None,
    ) is False
    assert _stamp(graph, "none-1") == first


def _apply(
    repo: EpisodeRepository, store: IngestApplyRunStore, sha: str, embed: Any, owner: str = "A",
) -> svc.ApplyReport:
    return asyncio.run(svc.apply(
        repo, store, approval_sha256=sha, snapshot=SNAP, namespaces=["default"], model=MODEL,
        embed=embed, max_embed_calls=100, owner_token=owner,
    ))


def test_apply_end_to_end_repairs_the_listed_targets(
    test_neo4j_repo: Any, tmp_path: Path
) -> None:
    graph = test_neo4j_repo
    repo = EpisodeRepository(graph)
    for uuid in ("e-1", "e-2"):
        _episode(graph, uuid)
    old = _episode(graph, "e-old")
    _receipted_vector(graph, "e-old", old, "m-0")
    done = _episode(graph, "e-done")
    _receipted_vector(graph, "e-done", done, MODEL)
    done_before = _stamp(graph, "e-done")

    report = svc.dry_run(repo, snapshot=SNAP, namespaces=["default"], model=MODEL)
    assert report["targets"] == 3
    sha = report["manifest_sha256"]
    assert _stamp(graph, "e-1")[0] is None  # a dry run wrote nothing

    calls: list[str] = []

    async def embed(text: str) -> list[float]:
        calls.append(text)
        return [0.25, 0.75]

    store = IngestApplyRunStore(db_path=tmp_path / "journal.db")
    result = _apply(repo, store, sha, embed)
    assert result.state == "APPLIED" and result.written == 3 and result.remaining == 0
    assert sorted(calls) == ["note e-1", "note e-2", "note e-old"]
    for uuid in ("e-1", "e-2", "e-old"):
        assert _stamp(graph, uuid)[:2] == ([0.25, 0.75], MODEL)
    assert _stamp(graph, "e-done") == done_before

    assert _listed(repo, ["default"]) == []
    after = svc.dry_run(repo, snapshot=SNAP, namespaces=["default"], model=MODEL)
    assert after["targets"] == 0
    row = store.get(sha)
    assert row is not None and row["state"] == "APPLIED" and row["embed_calls"] == 3


def test_writes_are_refused_while_the_namespace_fence_is_erasing(
    test_neo4j_repo: Any, tmp_path: Path
) -> None:
    graph = test_neo4j_repo
    repo = EpisodeRepository(graph)
    content = _episode(graph, "fz-1")
    sha = svc.dry_run(repo, snapshot=SNAP, namespaces=["default"], model=MODEL)["manifest_sha256"]
    store = IngestApplyRunStore(db_path=tmp_path / "journal.db")

    # Erasure already running: apply refuses before it spends a call.
    _fence(graph, "default", ["erase-in-flight"])
    calls: list[str] = []

    async def embed(text: str) -> list[float]:
        calls.append(text)
        return [0.5, 0.5]

    with pytest.raises(svc.ApplyRefused):
        _apply(repo, store, sha, embed)
    assert calls == [] and _stamp(graph, "fz-1")[0] is None
    assert repo.set_episode_content_embedding(
        "fz-1", [1.0, 0.0], MODEL, expected_content=content,
        embedding_input_sha256=sha256(content.encode()).hexdigest(),
        expected_embedding_at=None,
    ) is False

    # Erasure starting while the embedder runs: the write is refused and counted.
    _fence(graph, "default", [])

    async def embed_then_erase(text: str) -> list[float]:
        calls.append(text)
        _fence(graph, "default", ["erase-during-embed"])
        return [0.5, 0.5]

    result = _apply(repo, store, sha, embed_then_erase)
    assert result.refused == 1 and result.written == 0
    assert result.state == "INCOMPLETE"
    assert _stamp(graph, "fz-1")[0] is None

    # Once the erasure ends, a resume under a new owner finishes the approved target.
    _fence(graph, "default", [])
    resumed = _apply(repo, store, sha, embed, owner="B")
    assert resumed.state == "APPLIED"
    assert _stamp(graph, "fz-1")[:2] == ([0.5, 0.5], MODEL)
