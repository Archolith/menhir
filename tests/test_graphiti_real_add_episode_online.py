"""Online: the real Graphiti 1.0.1 ``add_episode`` through Menhir's ``GraphitiClient``.

One run against the throwaway Neo4j proves, through real ``graphiti_core.Graphiti.add_episode``:

(a) ``MenhirExtractionHook.extract_single_episode`` ran on the combined route with an active
    extraction receipt;
(b) the identity-gate, candidate-filter and node-pre-resolution hooks were each called;
(c) ``MenhirEdgeInvalidationHook`` was called when episode 2 contradicts a fact of episode 1;
(d) the stored Episodic uuid equals ``new_episode_uuid``;
(e) a real ``MenhirPublishFence`` ran inside the write, and a fence vetoed in ``before_write``
    left nothing of its episode in Neo4j.

Run with::

    MENHIR_TEST_NEO4J_URI=bolt://127.0.0.1:<port> pytest --run-online \\
        tests/test_graphiti_real_add_episode_online.py

"""

from __future__ import annotations

import asyncio
import os
import uuid as uuidlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import pytest

from graphiti_core import Graphiti
from graphiti_core.driver.neo4j_driver import Neo4jDriver
from graphiti_core.embedder.client import EMBEDDING_DIM, EmbedderClient
from graphiti_core.extraction_routing import SingleEpisodeExtractionResult
from graphiti_core.llm_client import LLMRuntime, LLMTransport

from menhir.infrastructure.graphiti_client import GraphitiClient
from menhir.infrastructure.graphiti_client_core import (
    edge_expiry_hook_kwargs,
    preserved_edge_attributes_kwargs,
    require_graphiti_fork_hooks,
)
from menhir.infrastructure.graphiti_disabled_clients import DisabledCrossEncoder
from menhir.infrastructure.graphiti_edge_invalidation import (
    guarded_preserved_edge_attributes_kwargs,
    invalidation_hook_kwargs,
)
from menhir.infrastructure.graphiti_extraction_policy import (
    MenhirExtractionHook,
    begin_extraction_receipt,
    clear_extraction_receipt,
)
from menhir.infrastructure.graphiti_resolution_policy import (
    MenhirCandidateFilterHook,
    MenhirIdentityGateHook,
    MenhirNodePreResolutionHook,
)
from menhir.infrastructure.publish_fence import (
    ClaimFence,
    GateFence,
    MenhirPublishFence,
    PublishFenced,
)
from tests._graphiti_clients import FAKE_MODEL, FakeLLMClient

WORKER = "gra-worker"
TEXT1 = "user: Alice lives in Paris."
TEXT2 = "user: Alice lives in Rome."
DATE1 = datetime(2024, 1, 1, tzinfo=timezone.utc)
DATE2 = datetime(2024, 2, 1, tzinfo=timezone.utc)
DATE3 = datetime(2024, 3, 1, tzinfo=timezone.utc)


# ------------------------------------------------------------------ harness
@dataclass
class Seed:
    tag: str
    ns: str
    q: str
    twin: str
    started: datetime

    def claim(self) -> ClaimFence:
        return ClaimFence(
            q_uuid=self.q,
            worker_id=WORKER,
            claim_started_at=self.started,
            namespace_key=self.ns,
            reserved_twin_uuid=self.twin,
        )


def _seed_graph(repo: Any, s: Seed, *, with_marker: bool = False) -> None:
    repo.execute(
        """
        MERGE (f:EvidenceNamespaceFence {namespace_key: $ns})
          ON CREATE SET f.generation = 0, f.created_at = datetime()
        SET f.erasure_epoch = 0, f.erasing_ops = []
        CREATE (q:Episodic {uuid: $q, group_id: $ns, namespace: $ns,
            processing_state: 'ENRICHING', processing_owner: $worker,
            processing_started_at: $started, processing_attempts: 2,
            reserved_twin_uuids: [$twin], publish_protocol: 2})
        """,
        params={
            "ns": s.ns,
            "q": s.q,
            "worker": WORKER,
            "started": s.started,
            "twin": s.twin,
        },
    )
    if with_marker:
        repo.execute(
            "CREATE (:ErasureMarker {namespace_key: $ns, subject_uuid: $q, op_id: $op})",
            params={"ns": s.ns, "q": s.q, "op": f"{s.tag}-op"},
        )


def _cleanup(repo: Any, tag: str) -> None:
    repo.execute(
        "MATCH ()-[r]->() WHERE r.group_id STARTS WITH $tag DELETE r",
        params={"tag": tag},
    )
    repo.execute(
        "MATCH (n) WHERE n.uuid STARTS WITH $tag OR n.group_id STARTS WITH $tag "
        "OR n.namespace_key STARTS WITH $tag OR n.subject_uuid STARTS WITH $tag "
        "OR n.op_id STARTS WITH $tag OR n.turn_id STARTS WITH $tag DETACH DELETE n",
        params={"tag": tag},
    )


def _one(repo: Any, query: str, **params: Any) -> dict[str, Any] | None:
    rows = repo.execute(query, params=params)
    return dict(rows[0]) if rows else None


class _FixedEmbedder(EmbedderClient):
    """Embedder returning one fixed-dimension vector for every text."""

    def __init__(self) -> None:
        self._vector = [1.0 / EMBEDDING_DIM] * EMBEDDING_DIM

    async def create(self, input_data: Any = None) -> list[float]:
        return list(self._vector)

    async def create_batch(self, input_data_list: list[str]) -> list[list[float]]:
        return [list(self._vector) for _ in input_data_list]


def _prompt_text(messages: list[Any]) -> str:
    parts: list[str] = []
    for message in messages:
        content = getattr(message, "content", None)
        parts.append(content if isinstance(content, str) else str(message))
    return "\n".join(parts)


def _reply(messages: list[Any], response_model: Any) -> dict[str, Any]:
    """Script the fake model by response model; episode 2 is the Rome text."""
    name = getattr(response_model, "__name__", "")
    text = _prompt_text(messages)
    rome = "Rome" in text
    stamp = "2024-02-01T00:00:00Z" if rome else "2024-01-01T00:00:00Z"
    if name == "CombinedExtraction":
        place = "Rome" if rome else "Paris"
        return {
            "extracted_entities": [
                {"name": "Alice", "entity_type_id": 0},
                {"name": place, "entity_type_id": 0},
            ],
            "edges": [
                {
                    "source_entity_name": "Alice",
                    "target_entity_name": place,
                    "relation_type": "LIVES_IN",
                    "fact": f"Alice lives in {place}",
                    "episode_indices": [0],
                }
            ],
        }
    if name == "BatchEdgeTimestamps":
        return {"timestamps": [{"valid_at": stamp, "invalid_at": None}]}
    if name == "EdgeTimestamps":
        return {"valid_at": stamp, "invalid_at": None}
    if name == "NodeResolutions":
        return {
            "entity_resolutions": [
                {"id": 0, "name": "Alice", "duplicate_candidate_id": 0},
                {"id": 1, "name": "Rome", "duplicate_candidate_id": -1},
            ]
        }
    if name == "EdgeDuplicate":
        return {"duplicate_facts": [], "contradicted_facts": [0] if rome else []}
    raise AssertionError(f"unexpected response_model {name}")


# ------------------------------------------------------------------ spies
class _ExtractionSpy:
    def __init__(self) -> None:
        self.inner = MenhirExtractionHook()
        self.calls: list[dict[str, Any]] = []

    async def extract_single_episode(self, context: Any) -> Any:
        result = await self.inner.extract_single_episode(context)
        route = "none"
        if isinstance(result, SingleEpisodeExtractionResult):
            route = "combined" if result.edges is not None else "nodes_only"
        elif result is not None:
            route = str(getattr(result, "value", result))
        self.calls.append(
            {
                "route": route,
                "nodes": len(getattr(result, "nodes", ()) or ()),
                "edges": len(getattr(result, "edges", ()) or ()),
            }
        )
        return result


class _IdentityGateSpy:
    def __init__(self) -> None:
        self.inner = MenhirIdentityGateHook()
        self.calls = 0

    async def evaluate_identity_gate(self, context: Any) -> Any:
        self.calls += 1
        return await self.inner.evaluate_identity_gate(context)


class _CandidateFilterSpy:
    def __init__(self) -> None:
        self.inner = MenhirCandidateFilterHook()
        self.calls = 0

    async def filter_candidate(self, context: Any) -> Any:
        self.calls += 1
        return await self.inner.filter_candidate(context)


class _NodePreResolutionSpy:
    def __init__(self) -> None:
        self.inner = MenhirNodePreResolutionHook(entity_types_enabled=False)
        self.calls = 0

    async def pre_resolve_node(self, context: Any) -> Any:
        self.calls += 1
        return await self.inner.pre_resolve_node(context)


class _InvalidationSpy:
    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls: list[str] = []

    async def decide_edge_invalidation(self, context: Any) -> Any:
        self.calls.append(str(getattr(context.reason, "value", context.reason)))
        return await self.inner.decide_edge_invalidation(context)


# ------------------------------------------------------------------ scenario
def _build_graphiti(driver: Neo4jDriver, spies: dict[str, Any]) -> Graphiti:
    hook_kwargs = invalidation_hook_kwargs(Graphiti, driver)
    invalidation = _InvalidationSpy(hook_kwargs["edge_invalidation_hook"])
    spies["invalidation"] = invalidation
    require_graphiti_fork_hooks(Graphiti)
    return Graphiti(
        graph_driver=driver,
        llm_runtime=LLMRuntime(
            model=LLMTransport(FakeLLMClient(_reply), models=[FAKE_MODEL]).model(FAKE_MODEL)
        ),
        embedder=_FixedEmbedder(),
        cross_encoder=DisabledCrossEncoder(),
        batch_edge_dedupe=True,
        single_episode_extraction_hook=spies["extraction"],
        identity_gate_hook=spies["identity"],
        candidate_filter_hook=spies["candidate"],
        node_pre_resolution_hook=spies["pre_resolution"],
        **edge_expiry_hook_kwargs(False, Graphiti),
        **{**hook_kwargs, "edge_invalidation_hook": invalidation},
        **guarded_preserved_edge_attributes_kwargs(
            preserved_edge_attributes_kwargs(False, False, Graphiti)
        ),
    )


async def _add_episode(
    client: GraphitiClient,
    seed: Seed,
    text: str,
    when: datetime,
) -> tuple[Any, Any]:
    receipt = begin_extraction_receipt(seed.q, text, source_description="user")
    try:
        result = await client.add_episode(
            name=f"{seed.tag}-episode",
            episode_body=text,
            source_description="user",
            reference_time=when,
            episode_uuid=seed.q,
            new_episode_uuid=seed.twin,
            group_id=seed.ns,
            publish_fence=MenhirPublishFence(seed.claim(), GateFence(epoch=0)),
        )
    finally:
        clear_extraction_receipt()
    return result, receipt


async def _run(repo: Any, s1: Seed, s2: Seed, s3: Seed) -> dict[str, Any]:
    driver = Neo4jDriver(
        uri=os.getenv("MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688"),
        user=os.getenv("MENHIR_TEST_NEO4J_USER", "neo4j"),
        password=os.getenv("MENHIR_TEST_NEO4J_PASSWORD", "testpassword"),
        database=os.getenv("MENHIR_TEST_NEO4J_DATABASE", "neo4j"),
    )
    try:
        await driver.build_indices_and_constraints()
        await driver.execute_query("CALL db.awaitIndexes(30)")
        spies: dict[str, Any] = {
            "extraction": _ExtractionSpy(),
            "identity": _IdentityGateSpy(),
            "candidate": _CandidateFilterSpy(),
            "pre_resolution": _NodePreResolutionSpy(),
        }
        native = _build_graphiti(driver, spies)
        client = GraphitiClient(client=native)

        first, receipt1 = await _add_episode(client, s1, TEXT1, DATE1)
        await driver.execute_query("CALL db.awaitIndexes(30)")
        second, receipt2 = await _add_episode(client, s2, TEXT2, DATE2)

        failure: str | None = None
        receipt3 = begin_extraction_receipt(s3.q, TEXT1, source_description="user")
        try:
            await client.add_episode(
                name=f"{s3.tag}-episode",
                episode_body=TEXT1,
                source_description="user",
                reference_time=DATE3,
                episode_uuid=s3.q,
                new_episode_uuid=s3.twin,
                group_id=s3.ns,
                publish_fence=MenhirPublishFence(s3.claim(), GateFence(epoch=0)),
            )
        except PublishFenced as exc:
            failure = exc.reason
        finally:
            clear_extraction_receipt()

        spies["results"] = [first, second]
        spies["receipts"] = [receipt1, receipt2]
        spies["receipt_failed"] = receipt3
        spies["failure"] = failure
        return spies
    finally:
        await driver.close()


@pytest.mark.online
def test_real_add_episode_proves_hooks_fence_and_rollback(test_neo4j_repo) -> None:
    pytest.importorskip("graphiti_core.publish_fence")
    tag = f"gra-{uuidlib.uuid4().hex[:8]}"
    main_ns = f"{tag}-ns"
    fail_ns = f"{tag}-fail"
    started = datetime.now(timezone.utc)
    s1 = Seed(tag, main_ns, f"{tag}-q1", f"{tag}-twin1", started)
    s2 = Seed(tag, main_ns, f"{tag}-q2", f"{tag}-twin2", started)
    s3 = Seed(tag, fail_ns, f"{tag}-q3", f"{tag}-twin3", started)
    try:
        _seed_graph(test_neo4j_repo, s1)
        _seed_graph(test_neo4j_repo, s2)
        _seed_graph(test_neo4j_repo, s3, with_marker=True)
        out = asyncio.run(_run(test_neo4j_repo, s1, s2, s3))

        # (a) the Menhir extraction hook ran on the combined route with an active receipt.
        assert any(call["route"] == "combined" for call in out["extraction"].calls)
        assert all(call["edges"] >= 1 for call in out["extraction"].calls if call["route"] == "combined")
        assert out["receipts"][0].raw_edge_count == 1
        assert out["receipts"][0].resolved_edge_count == 1
        assert out["receipts"][1].resolved_edge_count == 1

        # (b) each resolution hook was called.
        assert out["identity"].calls >= 1
        assert out["candidate"].calls >= 1
        assert out["pre_resolution"].calls >= 1

        # (c) the invalidation hook was asked when episode 2 contradicts episode 1.
        assert "contradiction" in out["invalidation"].calls

        # (d) the stored Episodic uuid equals new_episode_uuid.
        assert out["results"][0].episode.uuid == s1.twin
        assert out["results"][1].episode.uuid == s2.twin
        assert _one(
            test_neo4j_repo,
            "MATCH (e:Episodic {uuid: $u}) RETURN e.uuid AS uuid",
            u=s1.twin,
        ) == {"uuid": s1.twin}
        assert _one(
            test_neo4j_repo,
            "MATCH (e:Episodic {uuid: $u}) RETURN e.uuid AS uuid",
            u=s2.twin,
        ) == {"uuid": s2.twin}

        # The contradiction was applied through the real guard hook.
        rows = test_neo4j_repo.execute(
            "MATCH ()-[r:RELATES_TO {group_id: $ns}]->() "
            "RETURN r.fact AS fact, r.invalid_at AS invalid_at, r.expired_at AS expired_at",
            params={"ns": main_ns},
        )
        by_fact = {row["fact"]: row for row in rows}
        assert set(by_fact) == {"Alice lives in Paris", "Alice lives in Rome"}
        assert by_fact["Alice lives in Paris"]["invalid_at"] is not None
        assert by_fact["Alice lives in Paris"]["expired_at"] is not None

        # (e) the real MenhirPublishFence linked each queue node to its twin inside the write.
        for seed in (s1, s2):
            row = _one(
                test_neo4j_repo,
                "MATCH (q:Episodic {uuid: $q}) MATCH (g:Episodic {uuid: $t}) "
                "RETURN q.resolved_episode_uuid AS resolved, g.menhir_memory_uuid AS link",
                q=seed.q,
                t=seed.twin,
            )
            assert row == {"resolved": seed.twin, "link": seed.q}

        # A fence vetoed in before_write left nothing of that episode in Neo4j.
        assert out["failure"] == "erasure_marker"
        assert _one(
            test_neo4j_repo,
            "MATCH (e:Episodic {uuid: $t}) RETURN count(e) AS c",
            t=s3.twin,
        ) == {"c": 0}
        assert _one(
            test_neo4j_repo,
            "MATCH (e:Episodic {group_id: $ns}) WHERE e.uuid <> $q RETURN count(e) AS c",
            ns=fail_ns,
            q=s3.q,
        ) == {"c": 0}
        assert _one(
            test_neo4j_repo,
            "MATCH (n:Entity {group_id: $ns}) RETURN count(n) AS c",
            ns=fail_ns,
        ) == {"c": 0}
        assert _one(
            test_neo4j_repo,
            "MATCH ()-[r:RELATES_TO {group_id: $ns}]->() RETURN count(r) AS c",
            ns=fail_ns,
        ) == {"c": 0}
        assert _one(
            test_neo4j_repo,
            "MATCH (q:Episodic {uuid: $q}) RETURN q.resolved_episode_uuid AS resolved, "
            "q.lock_nonce AS nonce",
            q=s3.q,
        ) == {"resolved": None, "nonce": None}
    finally:
        _cleanup(test_neo4j_repo, tag)
