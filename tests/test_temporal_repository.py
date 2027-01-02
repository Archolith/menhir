"""Unit tests for the TEMPORAL direct-write path (SSOT-02 namespace fix).

Covers TemporalRepository, its MemoryGraphAdapter delegate, and the add_memory
MCP tool's TEMPORAL branch. No live Neo4j: a stub captures the Cypher/params.
"""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.namespace import tenant_scope_cypher
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.temporal_repository import TemporalRepository
from tests._erasure_fence_fakes import admit_copies


def _admit_on_arrival(store: Any) -> Any:
    """Give a fresh stub the admission its engine needs; ``dialect_for`` reads the class marker."""
    store.cypher_engine = getattr(type(store), "cypher_engine", None) or store.cypher_engine
    return admit_copies(store)


@dataclass
class _EchoNeo4j:
    """Stub Neo4j that records calls and admits the fenced write."""

    cypher_engine: str | None = None
    calls: list[dict[str, object]] = field(default_factory=list)

    def __post_init__(self) -> None:
        _admit_on_arrival(self)

    def execute(self, query: str, params: dict[str, object] | None = None) -> list[dict[str, object]]:
        self.calls.append({"query": query, "params": params or {}})
        return []


class _EchoFalkor(_EchoNeo4j):
    """Stub backend that reports the Falkor native-instant dialect."""

    cypher_engine = "falkor"


@dataclass
class _ErasingNeo4j:
    """Stub whose G-copy recheck reports an open erase or a marked cited source."""

    erasing_ops: int = 0
    marked: list[str] = field(default_factory=list)
    calls: list[dict[str, object]] = field(default_factory=list)

    def execute(
        self, query: str, params: dict[str, object] | None = None, **_kw: Any
    ) -> list[dict[str, object]]:
        self.calls.append({"query": query, "params": params or {}})
        if "AS erasing_ops" in query and "AS marked" in query:
            cited = list((params or {}).get("sources") or [])
            return [{
                "epoch": 0,
                "erasing_ops": self.erasing_ops,
                "marked": [uuid for uuid in cited if uuid in self.marked],
            }]
        return []

    def execute_write(self, work: Any, **_kw: Any) -> Any:
        return work(self)


class _ErasingFalkor(_ErasingNeo4j):
    """The same recheck answers on the Falkor dialect, with its fence lock."""

    cypher_engine = "falkor"
    fence_locks = SimpleNamespace(hold=lambda keys: nullcontext())


def _merges(calls: list[dict[str, object]]) -> list[dict[str, object]]:
    """The calls that ran the TEMPORAL MERGE statement."""
    return [call for call in calls if "MERGE (n:Entity" in str(call["query"])]


@pytest.mark.unit
def test_create_temporal_defaults_to_shared_default_group() -> None:
    neo4j = _EchoNeo4j()
    repo = TemporalRepository(neo4j)

    repo.create_temporal(content="renew passport", target_date="2027-02-16")

    params = neo4j.calls[0]["params"]
    assert params["group_id"] == ""
    assert params["namespace"] == "default"

@pytest.mark.unit
def test_create_temporal_stamps_explicit_namespace() -> None:
    neo4j = _EchoNeo4j()
    repo = TemporalRepository(neo4j)

    repo.create_temporal(
        content="private reminder", target_date="2027-02-16", namespace="private-ns",
    )

    params = neo4j.calls[0]["params"]
    # group_id is the load-bearing graphiti partition; namespace is the
    # defense-in-depth stamp recall's candidate filter reads.
    assert params["group_id"] == "private-ns"
    assert params["namespace"] == "private-ns"


@pytest.mark.unit
def test_adapter_forwards_namespace_to_temporal_repository() -> None:
    neo4j = _EchoNeo4j()
    adapter = MemoryGraphAdapter(neo4j=neo4j)

    adapter.create_temporal(
        content="c", target_date="2027-02-16", namespace="alpha",
    )

    params = neo4j.calls[0]["params"]
    assert params["group_id"] == "alpha"
    assert params["namespace"] == "alpha"


@pytest.mark.unit
def test_add_memory_tool_forwards_namespace_on_temporal_branch() -> None:
    from menhir.mcp.tools.ingest.add_memory import AddMemoryTool

    backend = MagicMock()
    backend.create_temporal = AsyncMock(return_value={
        "uuid": "t-1",
        "target_date": "2027-02-16",
    })
    tool = AddMemoryTool()
    tool.get_backend = MagicMock(return_value=backend)

    result = asyncio.run(tool.endpoint(
        text="renew passport",
        type="TEMPORAL",
        valid_at="2027-02-16",
        namespace="private-ns",
    ))

    assert "Created TEMPORAL memory uuid=t-1" in result
    backend.create_temporal.assert_awaited_once_with(
        content="renew passport",
        target_date="2027-02-16",
        source="claude-code",
        flagged=False,
        namespace="private-ns",
        turn_evidence_uuid=None,
    )


@pytest.mark.unit
def test_add_memory_tool_temporal_branch_normalizes_blank_namespace_to_none() -> None:
    from menhir.mcp.tools.ingest.add_memory import AddMemoryTool

    backend = MagicMock()
    backend.create_temporal = AsyncMock(return_value={
        "uuid": "t-2",
        "target_date": "2027-02-16",
    })
    tool = AddMemoryTool()
    tool.get_backend = MagicMock(return_value=backend)

    asyncio.run(tool.endpoint(
        text="renew passport", type="TEMPORAL", valid_at="2027-02-16", namespace="",
    ))

    backend.create_temporal.assert_awaited_once_with(
        content="renew passport",
        target_date="2027-02-16",
        source="claude-code",
        flagged=False,
        namespace=None,
        turn_evidence_uuid=None,
    )



@pytest.mark.unit
@pytest.mark.parametrize("dialect_class", [_EchoNeo4j, _EchoFalkor], ids=["neo4j", "falkor"])
def test_create_temporal_rejects_malformed_target_date_on_both_dialects(dialect_class) -> None:
    neo4j = dialect_class()
    repo = TemporalRepository(neo4j)

    with pytest.raises(ValueError, match="target_date"):
        repo.create_temporal(content="renew passport", target_date="2027-02-30")

    assert neo4j.calls == []


@pytest.mark.unit
def test_create_temporal_stores_normalised_target_date() -> None:
    neo4j = _EchoNeo4j()
    repo = TemporalRepository(neo4j)

    repo.create_temporal(content="renew passport", target_date="2027-02-16")

    assert neo4j.calls[0]["params"]["target_date"] == "2027-02-16"


@pytest.mark.unit
def test_create_temporal_rejects_unflagged_bootstrap_scope() -> None:
    neo4j = _EchoNeo4j()
    repo = TemporalRepository(neo4j)

    with pytest.raises(ValueError, match="bootstrap_scope requires flagged=true"):
        repo.create_temporal(
            content="renew passport",
            target_date="2027-02-16",
            user_flagged=False,
            bootstrap_scope="general",
        )

    assert neo4j.calls == []


@pytest.mark.unit
@pytest.mark.parametrize(
    ("raw_scope", "expected"),
    [
        (" GENERAL ", "general"),
        (" workspace: Project Alpha ", "workspace:project alpha"),
        (None, None),
        ("none", None),
    ],
)
def test_create_temporal_normalizes_bootstrap_scope(raw_scope, expected) -> None:
    neo4j = _EchoNeo4j()
    repo = TemporalRepository(neo4j)

    repo.create_temporal(
        content="renew passport",
        target_date="2027-02-16",
        user_flagged=True,
        bootstrap_scope=raw_scope,
    )

    assert neo4j.calls[0]["params"]["bootstrap_scope"] == expected


@pytest.mark.unit
def test_create_temporal_encodes_now_on_falkor() -> None:
    neo4j = _EchoFalkor()
    repo = TemporalRepository(neo4j)

    with patch(
        "menhir.infrastructure.falkor_instant.encode_instant",
        return_value="encoded-now",
    ) as mock_encode:
        repo.create_temporal(content="renew passport", target_date="2027-02-16")

    assert neo4j.calls[0]["params"]["now"] == "encoded-now"
    mock_encode.assert_called_once()


@pytest.mark.unit
def test_complete_temporal_encodes_now_on_falkor() -> None:
    neo4j = _EchoFalkor()
    repo = TemporalRepository(neo4j)

    with patch(
        "menhir.infrastructure.falkor_instant.encode_instant",
        return_value="encoded-now",
    ):
        assert repo.complete_temporal("uuid-1") is False

    assert neo4j.calls[0]["params"]["now"] == "encoded-now"


@pytest.mark.unit
@pytest.mark.parametrize("dialect_class", [_ErasingNeo4j, _ErasingFalkor], ids=["neo4j", "falkor"])
def test_create_temporal_refused_while_an_erase_is_listed(dialect_class) -> None:
    neo4j = dialect_class(erasing_ops=1)
    repo = TemporalRepository(neo4j)

    with pytest.raises(ErasedWriteRefusedError) as raised:
        repo.create_temporal(content="renew passport", target_date="2027-02-16")

    assert raised.value.code == "erase_in_progress"
    assert _merges(neo4j.calls) == []


@pytest.mark.unit
@pytest.mark.parametrize("dialect_class", [_ErasingNeo4j, _ErasingFalkor], ids=["neo4j", "falkor"])
def test_create_temporal_refused_when_the_cited_turn_evidence_is_marked(dialect_class) -> None:
    neo4j = dialect_class(marked=["turn-1"])
    repo = TemporalRepository(neo4j)

    with pytest.raises(ErasedWriteRefusedError) as raised:
        repo.create_temporal(
            content="renew passport",
            target_date="2027-02-16",
            turn_evidence_uuid="turn-1",
        )

    assert raised.value.code == "erased"
    assert raised.value.reason == "source_marked"
    assert _merges(neo4j.calls) == []


# ---------------------------------------------------------------------------
# list_in_window tenancy predicate (CF-106)
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# list_in_window tenancy predicate (CF-106)
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_list_in_window_unscoped_has_no_namespace_predicate() -> None:
    neo4j = _EchoNeo4j()
    repo = TemporalRepository(neo4j)

    repo.list_in_window(window_days=30)

    # The erase gate names the row's own silo to find its fence; it is not a scope predicate.
    gate = row_erasure_gate_cypher("n", "n, target_day")
    assert gate in neo4j.calls[0]["query"]
    query = neo4j.calls[0]["query"].replace(gate, "")
    params = neo4j.calls[0]["params"]
    assert "n.namespace" not in query
    assert params["tenant_namespaces"] is None


@pytest.mark.unit
def test_list_in_window_scoped_injects_namespace_predicate() -> None:
    neo4j = _EchoNeo4j()
    repo = TemporalRepository(neo4j)

    repo.list_in_window(window_days=30, namespace="tenantA")

    query = neo4j.calls[0]["query"]
    params = neo4j.calls[0]["params"]
    assert tenant_scope_cypher("n") in query
    assert params["tenant_namespaces"] == ["tenantA"]


@pytest.mark.unit
@pytest.mark.parametrize("namespace", ["", "  ", "default"])
def test_list_in_window_reads_a_blank_scope_as_the_default_silo(namespace: str) -> None:
    neo4j = _EchoNeo4j()

    TemporalRepository(neo4j).list_in_window(window_days=30, namespace=namespace)

    assert tenant_scope_cypher("n") in neo4j.calls[0]["query"]
    assert neo4j.calls[0]["params"]["tenant_namespaces"] == ["default", ""]


@pytest.mark.unit
def test_list_in_window_scoped_query_is_still_valid_shape() -> None:
    neo4j = _EchoNeo4j()
    repo = TemporalRepository(neo4j)

    repo.list_in_window(window_days=30, namespace="tenantA")

    query = neo4j.calls[0]["query"]
    assert query.index(tenant_scope_cypher("n")) < query.index("RETURN")
@pytest.mark.online
@pytest.mark.asyncio
async def test_lifecycle_transitions_survive_real_graph_generic_reads(test_neo4j_repo, stub_graphiti_client):
    """Use actual writers and graph projections; only semantic search seeds are stubbed."""
    from uuid import uuid4

    from menhir.infrastructure.artifact_repository import ArtifactRepository
    from menhir.mcp.formatters import _compact_memory_item, _compact_scored_item
    from menhir.services.recall_service import RecallService
    from menhir.services.scoring_service import ScoringService

    neo4j = test_neo4j_repo
    temporal = TemporalRepository(neo4j)
    artifacts = ArtifactRepository(neo4j)
    adapter = MemoryGraphAdapter(neo4j=neo4j)
    tag = "issue143-" + uuid4().hex
    artifact_ids = [tag + "-old", tag + "-new"]
    uuids = []
    try:
        reminder = temporal.create_temporal(content=tag + " submit report", target_date=date.today().isoformat())
        foreign = temporal.create_temporal(
            content=tag + " foreign report", target_date=date.today().isoformat(), namespace=tag,
        )
        uuids.extend([reminder["uuid"], foreign["uuid"]])
        for artifact_id in artifact_ids:
            created = artifacts.create_artifact(
                artifact_id=artifact_id, artifact_type="decision", summary=artifact_id,
                body="Use " + artifact_id, source="human", status="trusted",
                evidence=[{"kind": "test", "ref": artifact_id}],
            )
            assert created["status"] == "trusted"
            uuids.append(created["uuid"])
        old_uuid, new_uuid = uuids[2:]
        open_row = adapter.fetch_memory_by_uuid(reminder["uuid"], namespace="default")
        assert open_row["status"] == "open"
        assert "lifecycle_note" not in _compact_memory_item(open_row, tag="recent")
        assert "lifecycle_note" not in _compact_memory_item(
            adapter.fetch_memory_by_uuid(old_uuid, namespace="default"), tag="recent",
        )
        assert reminder["uuid"] in {row["uuid"] for row in temporal.list_in_window(namespace="default")}

        assert temporal.complete_temporal(reminder["uuid"])
        assert artifacts.supersede_artifact(*artifact_ids)
        assert reminder["uuid"] not in {row["uuid"] for row in temporal.list_in_window(namespace="default")}
        expected = {
            reminder["uuid"]: {"status": "completed"},
            old_uuid: {"artifact_status": "historical", "superseded_by": artifact_ids[1]},
            new_uuid: {"artifact_status": "trusted"},
        }
        # Every shared listing and explicit historical inspection uses the stored state.
        for rows in (
            adapter.fetch_recent_memories(limit=50, namespace="default"),
            adapter.fetch_memories_by_scope("PERSISTENT", limit=50, namespace="default"),
            [adapter.fetch_memory_by_uuid(node_uuid, namespace="default") for node_uuid in expected],
        ):
            by_uuid = {row["uuid"]: row for row in rows}
            assert foreign["uuid"] not in by_uuid
            for node_uuid, state in expected.items():
                for key, value in state.items():
                    assert by_uuid[node_uuid][key] == value
                item = _compact_memory_item(by_uuid[node_uuid], tag="recent")
                assert ("lifecycle_note" in item) == (node_uuid != new_uuid)
        stub_graphiti_client.search_scored_results = [(node_uuid, tag, .85) for node_uuid in uuids]
        recall = RecallService(graphiti_client=stub_graphiti_client, graph_adapter=adapter,
                               scoring_service=ScoringService())
        result = await recall.recall(tag, namespace="default", limit=10)
        items = {m.uuid: _compact_scored_item(m) for m in result.results}
        assert set(items) == set(expected)
        for node_uuid, state in expected.items():
            for key, value in state.items():
                assert items[node_uuid][key] == value
            assert ("lifecycle_note" in items[node_uuid]) == (node_uuid != new_uuid)
    finally:
        neo4j.execute("MATCH (n) WHERE n.uuid IN $uuids OR n.artifact_id IN $ids DETACH DELETE n",
                      {"uuids": uuids, "ids": artifact_ids})


@pytest.mark.unit
@pytest.mark.parametrize("source", ["user", "manual"])
@pytest.mark.parametrize(
    "claim_ns, turn_ns, allowed",
    [
        (None, "team", False),
        ("", "team", False),
        ("team", None, False),
        ("team", "", False),
        ("team", "other", False),
        ("team", "team ", False),
        ("team", "team", True),
        (None, "default", True),
        ("default", None, True),
        ("default", "", True),
    ],
)
def test_temporal_grounding_requires_same_silo(
    claim_ns: str | None, turn_ns: str | None, allowed: bool, source: str,
) -> None:
    """#1273: omitted write namespace denotes default even without a session."""
    neo4j = _EchoNeo4j()
    audit = MagicMock()
    evidence = MagicMock()
    evidence.fetch_by_uuid.return_value = {
        "turn_id": "turn", "role": "user", "declarant": "user",
        "namespace": turn_ns, "text": "renew passport",
    }
    TemporalRepository(neo4j).create_temporal(
        content="renew passport", target_date="2027-02-16", namespace=claim_ns,
        source=source, turn_evidence_uuid="turn", turn_evidence_repo=evidence, audit_recorder=audit,
    )
    assert neo4j.calls[0]["params"]["source"] == (source if allowed else "agent_inference")
    audit.assert_called_once()
    assert audit.call_args.kwargs["granted"] is allowed
    if not allowed:
        assert audit.call_args.kwargs["reason"] == "namespace mismatch"


@pytest.mark.unit
def test_temporal_gate_and_audit_log_only_error_types(caplog) -> None:
    from unittest.mock import MagicMock

    store = _EchoNeo4j()
    evidence = MagicMock()
    evidence.fetch_by_uuid.side_effect = RuntimeError("SyntheticPrivateMarker")
    audit = MagicMock(side_effect=ValueError("SyntheticPrivateMarker"))
    TemporalRepository(store).create_temporal(
        content="renew passport", target_date="2027-02-16", source="user",
        turn_evidence_uuid="turn-1", turn_evidence_repo=evidence, audit_recorder=audit,
    )
    assert store.calls[0]["params"]["source"] == "agent_inference"
    audit.assert_called_once()
    assert "RuntimeError" in caplog.text and "ValueError" in caplog.text
    assert "SyntheticPrivateMarker" not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
