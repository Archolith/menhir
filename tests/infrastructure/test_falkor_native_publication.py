"""#1197. Run Graphiti's real extraction and publication against an owned FalkorDBLite store."""

from __future__ import annotations

import asyncio
import threading
from importlib.metadata import version
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from menhir.config import MemorySettings
from menhir.core import runtime_preflight
from menhir.core.runtime import start_runtime, stop_runtime
from menhir.infrastructure import falkor
from menhir.infrastructure.falkor import FalkorStoreBusy
from menhir.infrastructure.falkor_structure_publication import project_publication_statement
from menhir.infrastructure.graph_backend import build_graph_backend, open_graph_store
from menhir.infrastructure.project_identity_binding import root_key_for
from menhir.infrastructure.project_scanner import DirEntry, FileEntry, ProjectScanResult
from menhir.infrastructure.publish_fence import PublishFenced
from menhir.infrastructure.structure_write_fence import IdentityClaim, StructureNameOwned

NAMES = ("Ada North", "Juniper Atlas")
FACT = "Ada North maintains Juniper Atlas."
BODY = "The Juniper Atlas maintenance assignment belongs to Ada North."


def _response(model: Any) -> dict[str, Any]:
    if model.__name__ in {"CombinedExtraction", "ExtractedEntities", "ExtractedEdges"}:
        payload: dict[str, Any] = {
            "extracted_entities": [
                {"name": NAMES[0], "entity_type_id": 0},
                {"name": NAMES[1], "entity_type_id": 0},
            ],
            "edges": [
                {
                    "source_entity_name": NAMES[0],
                    "target_entity_name": NAMES[1],
                    "relation_type": "MAINTAINS",
                    "fact": FACT,
                }
            ],
        }
        if model.__name__ == "ExtractedEntities":
            del payload["edges"]
        elif model.__name__ == "ExtractedEdges":
            del payload["extracted_entities"]
    elif model.__name__ == "NodeResolutions":
        payload = {
            "entity_resolutions": [
                {"id": 0, "name": NAMES[0], "duplicate_candidate_id": -1},
                {"id": 1, "name": NAMES[1], "duplicate_candidate_id": -1},
            ],
        }
    elif model.__name__ == "SummarizedEntities":
        payload = {
            "summaries": [
                {"name": NAMES[0], "summary": FACT},
                {"name": NAMES[1], "summary": FACT},
            ],
        }
    elif model.__name__ == "EdgeTimestamps":
        payload = {
            "valid_at": None,
            "invalid_at": None,
        }
    elif model.__name__ == "EdgeDuplicate":
        payload = {
            "duplicate_facts": [],
            "contradicted_facts": [],
        }
    elif model.__name__ == "BatchEdgeTimestamps":
        payload = {"timestamps": [{"valid_at": None, "invalid_at": None}]}
    elif model.__name__ == "EdgeDuplicateBatch":
        payload = {
            "edge_resolutions": [
                {"request_id": 0, "duplicate_facts": [], "contradicted_facts": []}
            ]
        }
    else:
        raise ValueError(f"Unknown model type: {model.__name__}")
    return model.model_validate(payload).model_dump()


def test_responses_match_graphiti_contracts() -> None:
    from graphiti_core.prompts.dedupe_edges import EdgeDuplicate, EdgeDuplicateBatch
    from graphiti_core.prompts.dedupe_nodes import NodeResolutions
    from graphiti_core.prompts.extract_edges import (
        BatchEdgeTimestamps,
        EdgeTimestamps,
        ExtractedEdges,
    )
    from graphiti_core.prompts.extract_nodes import (
        ExtractedEntities,
        SummarizedEntities,
    )
    from graphiti_core.prompts.extract_nodes_and_edges import CombinedExtraction

    combined = _response(CombinedExtraction)
    assert [item["name"] for item in combined["extracted_entities"]] == list(NAMES)
    assert combined["edges"][0]["fact"] == FACT
    for model in (
        ExtractedEntities,
        ExtractedEdges,
        NodeResolutions,
        SummarizedEntities,
        EdgeTimestamps,
        EdgeDuplicate,
        EdgeDuplicateBatch,
        BatchEdgeTimestamps,
    ):
        assert _response(model)


def _install_providers(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from graphiti_core.cross_encoder.openai_reranker_client import OpenAIRerankerClient
    from graphiti_core.embedder.openai import OpenAIEmbedder

    from menhir.infrastructure.graphiti_llm_adapter import MenhirOpenAIGenericClient

    calls: list[str] = []

    async def generate(
        self: Any, messages: Any, response_model: Any = None, **kwargs: Any
    ) -> dict[str, Any]:
        assert messages and response_model is not None
        calls.append(response_model.__name__)
        return _response(response_model)

    async def embed(self: Any, input_data: Any) -> list[float]:
        return [1.0] + [0.0] * (self.config.embedding_dim - 1)

    async def batch(self: Any, input_data_list: list[str]) -> list[list[float]]:
        return [await embed(self, text) for text in input_data_list]

    async def rank(
        self: Any, query: str, passages: list[str]
    ) -> list[tuple[str, float]]:
        return [(text, 1.0) for text in passages]

    monkeypatch.setattr(runtime_preflight, "venv_guard_applies", lambda: False)
    monkeypatch.setattr(
        runtime_preflight, "check_llama_connectivity", lambda **kw: True
    )
    monkeypatch.setattr(MenhirOpenAIGenericClient, "generate_response", generate)
    monkeypatch.setattr(OpenAIEmbedder, "create", embed)
    monkeypatch.setattr(OpenAIEmbedder, "create_batch", batch)
    monkeypatch.setattr(OpenAIRerankerClient, "rank", rank)
    return calls


async def test_native_combined_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the pinned extractor and provider fixtures even without the Linux runtime."""
    from datetime import UTC, datetime
    from graphiti_core.nodes import EpisodeType, EpisodicNode
    from menhir.infrastructure.graphiti_extraction_policy import (
        _run_graphiti_combined_extraction,
        begin_extraction_receipt,
        clear_extraction_receipt,
    )

    from menhir.infrastructure.graphiti_llm_adapter import MenhirOpenAIGenericClient
    from tests._graphiti_clients import make_clients

    calls = _install_providers(monkeypatch)
    now = datetime.now(UTC)
    ep = EpisodicNode(
        name="assignment",
        group_id="fixture",
        source=EpisodeType.text,
        source_description="agent",
        content=BODY,
        valid_at=now,
        created_at=now,
    )
    # Graphiti 1.0 prompts run through ``GraphitiClients.llm_runtime`` (a real bundle).
    clients = make_clients(MenhirOpenAIGenericClient(client=object()), max_coroutines=1)
    receipt = begin_extraction_receipt(ep.uuid, BODY, source_description="agent")
    try:
        nodes, edges, _ = await _run_graphiti_combined_extraction(
            clients, ep, [], None, None, None, receipt
        )
    finally:
        clear_extraction_receipt()
    assert receipt.graphiti_episode_uuid == ep.uuid
    assert "CombinedExtraction" in calls
    assert [node.name for node in nodes] == list(NAMES)
    assert len(edges) == 1
    edge = edges[0]
    assert (edge.source_node_uuid, edge.target_node_uuid) == (
        nodes[0].uuid,
        nodes[1].uuid,
    )
    assert (edge.name, edge.fact, edge.group_id, edge.episodes) == (
        "MAINTAINS",
        FACT,
        ep.group_id,
        [ep.uuid],
    )


def _published_graph(store: Any, ns: str, twin: str) -> dict[str, Any]:
    """What is stored for a publish, so a failed check shows which part is missing (#1633)."""
    return {
        "links": store.execute(
            "MATCH (ep:Episodic {uuid:$twin})-[m:MENTIONS]->(n) "
            "RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels, m.group_id AS group_id",
            params={"twin": twin},
        ),
        "entities": store.execute(
            "MATCH (n:Entity) WHERE n.group_id = $ns "
            "RETURN n.uuid AS uuid, n.name AS name, labels(n) AS labels",
            params={"ns": ns},
        ),
        "facts": store.execute(
            "MATCH (a)-[r:RELATES_TO]->(b) WHERE r.group_id = $ns "
            "RETURN a.uuid AS src, b.uuid AS dst, r.uuid AS uuid, r.name AS relation, "
            "r.episodes AS evidence",
            params={"ns": ns},
        ),
    }


async def _check_ready(ctx: Any, ns: str, queued: str, twin: str) -> None:
    adapter = ctx.built.graph_adapter
    status = adapter.fetch_episode_processing(queued)
    assert status["processing_state"] == "READY"
    assert status["resolved_episode_uuid"] == twin
    assert adapter.fetch_memory_by_uuid(twin, namespace=ns)
    assert not adapter.fetch_memory_by_uuid(twin, namespace=ns + "-other")
    rows = ctx.built.neo4j.execute(
        "MATCH (ep:Episodic {uuid:$twin})-[:MENTIONS]->(a:Entity)-[r:RELATES_TO]->(b:Entity) "
        "MATCH (ep)-[:MENTIONS]->(b) "
        "RETURN ep.group_id AS ep_group, a.group_id AS src_group, b.group_id AS dst_group, "
        "r.group_id AS rel_group, a.name AS src, b.name AS dst, r.name AS relation, "
        "r.fact AS fact, r.episodes AS evidence",
        params={"twin": twin},
    )
    assert len(rows) == 1, (rows, _published_graph(ctx.built.neo4j, ns, twin))
    row = rows[0]
    assert all(
        row[k] == ns for k in ("ep_group", "src_group", "dst_group", "rel_group")
    )
    assert (row["src"], row["dst"]) == NAMES
    assert row["relation"] == "MAINTAINS" and row["fact"] == FACT
    assert twin in row["evidence"]
    result = await ctx.built.context_builder.build_context(
        NAMES[1], max_tokens=800, namespace=ns
    )
    assert FACT in result.context, result.context


def _check_veto(store: Any, queued: str, twin: str) -> None:
    rows = store.execute(
        "MATCH (q:Episodic {uuid:$q}) RETURN q.resolved_episode_uuid AS linked, q.processing_state AS state",
        params={"q": queued},
    )
    assert len(rows) == 1 and not rows[0]["linked"] and rows[0]["state"] != "READY", (
        rows
    )
    assert not store.execute(
        "MATCH (t:Episodic {uuid:$id}) RETURN t.uuid", params={"id": twin}
    )
    assert not store.execute(
        "MATCH (n:Entity) WHERE n.name IN $names RETURN n.uuid",
        params={"names": list(NAMES)},
    )
    assert not store.execute(
        "MATCH ()-[r:RELATES_TO]->() WHERE r.fact = $fact RETURN r.uuid",
        params={"fact": FACT},
    )


@pytest.mark.online
@pytest.mark.timeout(180)
@pytest.mark.parametrize("revoke", [False, True], ids=["published", "ownership-lost"])
async def test_native_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, revoke: bool
) -> None:
    pytest.importorskip("redislite.falkordb_client")
    from scripts.falkordblite_compatibility import required_versions

    expected = required_versions()
    installed = {name: version(name) for name in expected}
    print("Native publication dependencies", installed)
    assert installed == expected
    settings = MemorySettings(
        graph_backend="falkor",
        falkor_db_path=str(tmp_path / "publication.rdb"),
        neo4j_uri="bolt://127.0.0.1:1",
        local_llm_embed_model="nomic-embed-text",
        benchmark_mode=False,
        recall_rerank_enabled=False,
        anchored_time_resolver_enabled=False,
    )
    ns = "native-" + uuid4().hex[:10]
    calls = _install_providers(monkeypatch)
    from menhir.infrastructure import falkor_publish

    real_dispatch = falkor_publish.dispatch_publish
    observed: list[tuple[str, str, str]] = []

    async def observe(capture: Any, dispatch: Any) -> Any:
        # #1483: the publish is composed first and runs as one command, whose guard re-checks the
        # claim. Change the persisted owner at the last possible moment, after composition and
        # before the command runs, from another connection. The real fence decides.
        if revoke:
            capture._falkor_repo.execute(
                "MATCH (q:Episodic {uuid:$q}) WHERE q.processing_owner IS NOT NULL "
                "SET q.processing_owner = 'replacement'",
                {"q": dispatch.q_uuid},
            )
        try:
            outcome = await real_dispatch(capture, dispatch)
        except PublishFenced as exc:
            observed.append((dispatch.q_uuid, dispatch.episode_uuid, exc.reason))
            raise
        observed.append((dispatch.q_uuid, dispatch.episode_uuid, "accepted"))
        return outcome

    monkeypatch.setattr(falkor_publish, "dispatch_publish", observe)
    ctx = await start_runtime(settings)
    try:
        assert build_graph_backend(ctx.built.neo4j).name == "falkor"
        assert ctx.scheduler is not None and ctx.capabilities.enrichment_ready
        with pytest.raises(FalkorStoreBusy), open_graph_store(settings) as other:
            other.execute("RETURN 1 AS probe")
        result = await ctx.built.ingest_service.queue_episode_for_enrichment(
            episode=BODY,
            session=ctx.session,
            source="agent",
            namespace=ns,
            store_only=False,
        )
        queued = result.episode_id
        assert queued
        for _ in range(300):
            status = ctx.built.graph_adapter.fetch_episode_processing(queued) or {}
            if status.get("processing_state") in {"READY", "FAILED"} or (
                revoke and observed
            ):
                break
            await asyncio.sleep(0.1)
        assert observed, (status, calls)
        assert "CombinedExtraction" in calls or {
            "ExtractedEntities",
            "ExtractedEdges",
        } <= set(calls)
        twin = observed[0][1]
        assert twin and twin != queued
        assert observed == [(queued, twin, "owner_changed" if revoke else "accepted")]
        if revoke:
            _check_veto(ctx.built.neo4j, queued, twin)
        else:
            await _check_ready(ctx, ns, queued, twin)
    finally:
        await stop_runtime()

    if revoke:
        # Inspect persisted state without starting a worker that could reclaim the abandoned lease.
        with open_graph_store(settings) as store:
            _check_veto(store, queued, twin)
    else:
        reopened = await start_runtime(settings)
        try:
            await _check_ready(reopened, ns, queued, twin)
        finally:
            await stop_runtime()


# ---------------------------------------------------------------------------
# #1533. One structure name, two project identities racing on FalkorDBLite
# ---------------------------------------------------------------------------

_RACE_NAME = "race-project"
_RACE_ROOT = "/srv/race"
_RACE_HOST = "host-a"


def _race_claim(project_id: str, generation: int = 1) -> IdentityClaim:
    return IdentityClaim(
        project_id=project_id,
        # One root per identity: (bound_host, root_key) is unique in the schema.
        root_key=root_key_for(f"{_RACE_ROOT}/{project_id}"),
        generation=generation,
        host=_RACE_HOST,
    )


def _race_scan(name: str, claim: IdentityClaim) -> ProjectScanResult:
    """The minimal scan shape ``write_project`` accepts, under *claim*'s identity."""
    return ProjectScanResult(
        name=name,
        root_path=f"{_RACE_ROOT}/{claim.project_id}",
        stack="python",
        description="race fixture",
        directories=[DirEntry(rel_path="src", purpose="source")],
        files=[FileEntry(rel_path="src/main.py", file_mtime=1.0)],
        files_discovered=1,
        files_eligible=1,
        files_indexed=1,
        scan_fingerprint="race-fp",
        project_id=claim.project_id,
        identity_generation=claim.generation,
        scan_generation=1,
    )


def _bound_identity(repo: Any, claim: IdentityClaim) -> None:
    """Create the bound identity node directly, as the publication guard reads it."""
    repo.execute(
        """
        CREATE (:ProjectIdentity {
            project_id: $project_id, state: 'bound', bound_host: $host,
            root_key: $root_key, claim_generation: $generation,
            structure_scan_generation: $scan_generation
        })
        """,
        {
            "project_id": claim.project_id, "host": claim.host,
            "root_key": claim.root_key, "generation": claim.generation,
            "scan_generation": 1,
        },
    )


def _name_owners(repo: Any, name: str) -> list[dict[str, Any]]:
    return repo.execute(
        "MATCH (e:Entity {structure_project: $name, structure_role: 'project'}) "
        "RETURN e.structure_project_id AS id",
        {"name": name},
    )


class _EmptyRepo:
    """A repository with no store: every read answers no rows."""

    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return []


def test_publication_statement_guards_name_ownership_before_any_project_write() -> None:
    """Offline: the composed FalkorDB command checks the name BEFORE writing the project."""
    claim = _race_claim("offline-project")
    statement, _ = project_publication_statement(
        _EmptyRepo(), claim, _race_scan(_RACE_NAME, claim), "session", "user"
    )

    guard = statement.index("WHERE rival_owners = 0")
    writes = [
        statement.index(marker)
        for marker in ("MERGE ", "CREATE ", "DELETE ", "REMOVE ")
        if marker in statement
    ]

    assert writes, "the publication statement writes nothing"
    assert guard < min(writes)
    # Nothing updates state before the guard: on the command plan the identity probe is the
    # first write step, which a refused publication never reaches (#1175).
    before_guard = statement[:guard]
    assert "SET " not in before_guard
    assert guard < statement.index("SET p.last_publication_probe")


def _race_publish(
    repo: Any,
    claim: IdentityClaim,
    scan: ProjectScanResult,
    barrier: threading.Barrier,
    outcomes: list[Any],
    index: int,
) -> None:
    """One racer: publishes its own scan and records its own result or exception."""
    try:
        barrier.wait()
        outcomes[index] = repo.publish_project(claim, scan, "session", "user")
    except BaseException as exc:  # asserted in the main thread
        outcomes[index] = exc


def _race_two_identities(
    repo: Any, claims: list[IdentityClaim], scans: list[ProjectScanResult]
) -> list[Any]:
    barrier = threading.Barrier(2, timeout=30)
    outcomes: list[Any] = [None, None]
    threads = [
        threading.Thread(
            target=_race_publish, args=(repo, claim, scan, barrier, outcomes, index)
        )
        for index, (claim, scan) in enumerate(zip(claims, scans, strict=True))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert not any(thread.is_alive() for thread in threads)
    return outcomes


def _assert_one_winner(outcomes: list[Any]) -> None:
    """Exactly one publish committed; the other was refused as StructureNameOwned."""
    winners = [outcome for outcome in outcomes if isinstance(outcome, dict)]
    refusals = [outcome for outcome in outcomes if isinstance(outcome, StructureNameOwned)]

    assert len(winners) == 1, outcomes
    assert len(refusals) == 1, outcomes


@pytest.mark.online
@pytest.mark.timeout(180)
def test_two_identities_racing_for_one_name_have_one_winner(tmp_path: Path) -> None:
    """#1533: FalkorDB takes no name lock, because ownership read and project write are one
    command and the store runs write commands one at a time."""
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure import falkor_schema

    repo = falkor.FalkorLiteRepository(tmp_path / "name-race.rdb")
    try:
        falkor_schema.bootstrap_phase_one(repo, require_graphiti=False)

        # Control: once identity one has published the name, identity two is refused.
        control = f"control-{uuid4().hex[:8]}"
        first = _race_claim(f"first-{uuid4().hex[:8]}")
        second = _race_claim(f"second-{uuid4().hex[:8]}")
        for claim in (first, second):
            _bound_identity(repo, claim)
        repo.publish_project(first, _race_scan(control, first), "session", "user")
        with pytest.raises(StructureNameOwned):
            repo.publish_project(second, _race_scan(control, second), "session", "user")
        assert len(_name_owners(repo, control)) == 1

        for _round in range(20):
            name = f"race-{uuid4().hex[:8]}"
            claims = [_race_claim(f"{name}-a"), _race_claim(f"{name}-b")]
            scans = [_race_scan(name, claim) for claim in claims]
            for claim in claims:
                _bound_identity(repo, claim)

            outcomes = _race_two_identities(repo, claims, scans)

            _assert_one_winner(outcomes)
            assert len(_name_owners(repo, name)) == 1, (name, _name_owners(repo, name))
    finally:
        repo.close()
