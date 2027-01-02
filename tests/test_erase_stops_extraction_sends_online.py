"""Online: an erase stops every later extraction request that would carry its text.

The fake model and embedder send each request through the real
``acall_with_rate_limit_backoff``; the real worker runs ``run_graphiti_extraction``, which binds
the send guard around extraction. A model call starts an erase while the extraction is in flight.
After the erase, no request carrying the erased memory's words leaves, the erase reports
``erased``, and the interrupted memory is requeued when it was not the erase target.

Neo4j only: the shared Graphiti harness seeds and cleans the graph through a ``Neo4jDriver`` and
Neo4j Cypher, with no FalkorDB counterpart.
"""

from __future__ import annotations

import asyncio
import os
import uuid as uuidlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import pytest
from graphiti_core import Graphiti
from graphiti_core.driver.neo4j_driver import Neo4jDriver
from graphiti_core.embedder.client import EMBEDDING_DIM, EmbedderClient
from graphiti_core.llm_client import LLMRuntime, LLMTransport

from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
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
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.openai_rate_limit import acall_with_rate_limit_backoff
from menhir.infrastructure.publish_fence import ClaimFence, GateFence, MenhirPublishFence
from menhir.services.erasure_coordinator import ERASED, ErasureCoordinator
from menhir.services.ingest_service import IngestService
from tests._graphiti_clients import FAKE_MODEL, FakeLLMClient

pytestmark = pytest.mark.online

WORKER = "egs-worker"
M_TEXT = "user: Alice lives in Paris. Her door code is KESTREL."
TEXT1 = "user: Alice lives in Paris."
TEXT2 = "user: Alice lives in Rome."
DATE1 = datetime(2024, 1, 1, tzinfo=timezone.utc)
DATE2 = datetime(2024, 2, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class _Seed:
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


@dataclass
class _State:
    target: str
    at: int
    erase: dict[str, Any] | None = None
    armed: bool = False
    before: list[tuple[str, bool]] = field(default_factory=list)
    after_llm: list[tuple[str, bool]] = field(default_factory=list)
    after_embed: list[str] = field(default_factory=list)

    @property
    def word(self) -> str:
        return "KESTREL" if self.target == "other" else "Rome"


def _seed_graph(repo: Any, seed: _Seed) -> None:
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
            "ns": seed.ns,
            "q": seed.q,
            "worker": WORKER,
            "started": seed.started,
            "twin": seed.twin,
        },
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


def _prompt_text(messages: list[Any]) -> str:
    parts: list[str] = []
    for message in messages:
        content = getattr(message, "content", None)
        parts.append(content if isinstance(content, str) else str(message))
    return "\n".join(parts)


def _reply(messages: list[Any], response_model: Any) -> dict[str, Any]:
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


async def _before_llm_send(
    state: _State,
    messages: list[Any],
    response_model: Any,
    erase: Callable[[], Any],
) -> None:
    name = getattr(response_model, "__name__", "")
    text = _prompt_text(messages)
    if state.erase is not None:
        state.after_llm.append((name, state.word in text))
        return
    if not state.armed:
        return
    state.before.append((name, state.word in text))
    if len(state.before) > state.at:
        state.erase = await asyncio.to_thread(erase)


class _BackoffLLMClient(FakeLLMClient):
    """Fake model whose every request runs through the real rate-limit wrapper."""

    def __init__(
        self, reply: Any, *, state: _State, erase: Callable[[], Any]
    ) -> None:
        super().__init__(reply)
        self._state = state
        self._erase = erase

    async def _generate_response(
        self,
        messages: list[Any],
        response_model: Any = None,
        max_tokens: int = 0,
        model_size: Any = None,
        *,
        model: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        async def send() -> dict[str, Any]:
            return await self._send(
                messages, response_model, max_tokens, model_size, model
            )

        return await acall_with_rate_limit_backoff(send, label="test.extraction.llm")

    async def _send(
        self,
        messages: list[Any],
        response_model: Any,
        max_tokens: int,
        model_size: Any,
        model: str | None,
    ) -> dict[str, Any]:
        await _before_llm_send(self._state, messages, response_model, self._erase)
        return await super()._generate_response(
            messages, response_model, max_tokens, model_size, model=model
        )


class _Embedder(EmbedderClient):
    """Fixed-vector embedder whose every request runs through the real rate-limit wrapper."""

    def __init__(self, state: _State) -> None:
        self._state = state
        self._vector = [1.0 / EMBEDDING_DIM] * EMBEDDING_DIM

    async def create(self, input_data: Any = None) -> list[float]:
        async def send() -> list[float]:
            return await self._send_create(input_data)

        return await acall_with_rate_limit_backoff(
            send, label="test.extraction.embed.create"
        )

    async def _send_create(self, input_data: Any) -> list[float]:
        if self._state.erase is not None:
            self._state.after_embed.append(str(input_data))
        return list(self._vector)

    async def create_batch(self, input_data_list: list[str]) -> list[list[float]]:
        async def send() -> list[list[float]]:
            return await self._send_create_batch(input_data_list)

        return await acall_with_rate_limit_backoff(
            send, label="test.extraction.embed.batch"
        )

    async def _send_create_batch(
        self, input_data_list: list[str]
    ) -> list[list[float]]:
        if self._state.erase is not None:
            self._state.after_embed.extend(map(str, input_data_list))
        return [list(self._vector) for _ in input_data_list]


def _build_graphiti(driver: Neo4jDriver, llm: Any, embedder: Any) -> Graphiti:
    hook_kwargs = invalidation_hook_kwargs(Graphiti, driver)
    require_graphiti_fork_hooks(Graphiti)
    return Graphiti(
        graph_driver=driver,
        llm_runtime=LLMRuntime(
            model=LLMTransport(llm, models=[FAKE_MODEL]).model(FAKE_MODEL)
        ),
        embedder=embedder,
        cross_encoder=DisabledCrossEncoder(),
        batch_edge_dedupe=True,
        single_episode_extraction_hook=MenhirExtractionHook(),
        identity_gate_hook=MenhirIdentityGateHook(),
        candidate_filter_hook=MenhirCandidateFilterHook(),
        node_pre_resolution_hook=MenhirNodePreResolutionHook(entity_types_enabled=False),
        **edge_expiry_hook_kwargs(False, Graphiti),
        **hook_kwargs,
        **guarded_preserved_edge_attributes_kwargs(
            preserved_edge_attributes_kwargs(False, False, Graphiti)
        ),
    )


async def _add_episode(
    client: GraphitiClient, seed: _Seed, text: str, when: datetime
) -> Any:
    begin_extraction_receipt(seed.q, text, source_description="user")
    try:
        return await client.add_episode(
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


def _coordinator(repo: Any, tmp_path: Any) -> tuple[Any, ErasureCoordinator]:
    adapter = MemoryGraphAdapter(neo4j=repo)
    db = tmp_path / "erase-stops-extraction.db"
    return adapter, ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )


def _row(repo: Any, q: str) -> dict[str, Any] | None:
    rows = repo.execute(
        "MATCH (n:Episodic {uuid: $q}) RETURN n.processing_state AS state, "
        "coalesce(toInteger(n.processing_attempts), 0) AS attempts, "
        "n.processing_error AS error, n.resolved_episode_uuid AS resolved",
        params={"q": q},
    )
    return dict(rows[0]) if rows else None


async def _run(
    repo: Any,
    tmp_path: Any,
    s0: _Seed,
    s1: _Seed,
    s2: _Seed,
    *,
    target: str,
    at: int,
) -> _State:
    driver = Neo4jDriver(
        uri=os.environ["MENHIR_TEST_NEO4J_URI"],
        user=os.environ["MENHIR_TEST_NEO4J_USER"],
        password=os.environ["MENHIR_TEST_NEO4J_PASSWORD"],
        database="neo4j",
    )
    state = _State(target=target, at=at)

    def erase() -> dict[str, Any]:
        _adapter, coord = _coordinator(repo, tmp_path)
        return coord.erase_memory(s1.q if target == "other" else s2.q)

    embedder = _Embedder(state)
    llm = _BackoffLLMClient(_reply, state=state, erase=erase)
    try:
        await driver.build_indices_and_constraints()
        await driver.execute_query("CALL db.awaitIndexes(30)")
        client = GraphitiClient(
            client=_build_graphiti(driver, llm, embedder),
            embedder_ref=embedder,
        )
        await _add_episode(client, s0, TEXT1, DATE1)
        await driver.execute_query("CALL db.awaitIndexes(30)")
        await _add_episode(client, s1, M_TEXT, DATE1)
        repo.execute(
            "MATCH (q:Episodic {uuid: $q}) SET q.processing_state = 'READY', "
            "q.content = $c REMOVE q.processing_owner, q.processing_started_at",
            params={"q": s1.q, "c": M_TEXT},
        )
        repo.execute(
            "MATCH (q:Episodic {uuid: $q}) SET q.processing_state = 'PENDING', "
            "q.processing_attempts = 0, q.name = $name, q.content = $c, "
            "q.source = 'user' REMOVE q.processing_owner, q.processing_started_at, "
            "q.processing_lease_expires_at",
            params={"q": s2.q, "name": f"{s2.tag}-episode", "c": TEXT2},
        )
        await driver.execute_query("CALL db.awaitIndexes(30)")
        state.armed = True
        adapter = MemoryGraphAdapter(neo4j=repo)
        service = IngestService(
            graphiti_client=client, graph_adapter=adapter, llm=None
        )
        await service._process_pending_episode(s2.q)
        return state
    finally:
        await driver.close()


@pytest.mark.parametrize("target", ["other", "self"])
@pytest.mark.parametrize("at", [0, 1, 2, 3])
def test_erase_stops_extraction_sends(
    test_neo4j_repo: Any,
    tmp_path: Any,
    target: str,
    at: int,
) -> None:
    tag = f"egs-{uuidlib.uuid4().hex[:8]}"
    started = datetime.now(timezone.utc)
    ns = f"{tag}-ns"
    s0 = _Seed(tag, ns, f"{tag}-q0", f"{tag}-twin0", started)
    s1 = _Seed(tag, ns, f"{tag}-q1", f"{tag}-twin1", started)
    s2 = _Seed(tag, ns, f"{tag}-q2", f"{tag}-twin2", started)
    try:
        _seed_graph(test_neo4j_repo, s0)
        _seed_graph(test_neo4j_repo, s1)
        _seed_graph(test_neo4j_repo, s2)
        test_neo4j_repo.execute(
            "MATCH (q:Episodic) WHERE q.uuid IN $qs "
            "SET q.publish_protocol_claimed_at = q.processing_started_at",
            params={"qs": [s0.q, s1.q, s2.q]},
        )
        state = asyncio.run(
            _run(test_neo4j_repo, tmp_path, s0, s1, s2, target=target, at=at)
        )
        if state.erase is None:
            assert at > 1, "every extraction makes at least two model calls"
            pytest.skip("fewer model calls than this")
        assert state.erase.get("reason") == ERASED
        leaked = [name for name, carries in state.after_llm if carries]
        leaked += [
            text for text in state.after_embed if state.word in text
        ]
        assert leaked == []
        row = _row(test_neo4j_repo, s2.q)
        if target == "other":
            assert row is not None
            assert row["state"] == "PENDING"
            assert row["attempts"] == 0
            assert row["error"] is None
            assert row["resolved"] is None
        else:
            assert row is None or (
                row["state"] != "PENDING" and row["resolved"] is None
            )
    finally:
        _cleanup(test_neo4j_repo, tag)
