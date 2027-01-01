import asyncio
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from menhir.config import MemorySettings
from tests.e2e._harness.providers import local_provider_environment
from tests.e2e._harness.scripted_provider import Call, Rule, Script

BACKENDS = ("neo4j", "falkor")

SHARED_ENTITY = "Harbor Relay"
# Only A names these entities, and the names carry a canary, so name-only readers are covered.
A_UNIQUE_ENTITY = "Green Notebook afactcanary02"
A_ONLY_ENTITIES = (A_UNIQUE_ENTITY, "Amber Ledger afactcanary02")
B_UNIQUE_ENTITY = "Blue Folder"
A_MERGED_ENTITY = "Harbor Relay Depot"

CANARY_A_RAW = "arawcanary01"
CANARY_A_FACT = "afactcanary02"
CANARY_A_MERGED = "amergedcanary03"
CANARY_A_COMPRESSED = "acompressedcanary04"
CANARY_A_TYPED = "atypedcanary05"
CANARY_B = "bcanary06"
CANARY_SUGGESTED = "scanary07"

A_CANARIES = (
    CANARY_A_RAW,
    CANARY_A_FACT,
    CANARY_A_MERGED,
    CANARY_A_COMPRESSED,
    CANARY_A_TYPED,
)

WAKE_ATTRIBUTE = "wake"
A_WAKE = "07:30"
B_WAKE = "06:00"

A_TEXT = (
    f"{CANARY_A_RAW} Harbor Relay keeps the green notebook on the shelf. "
    f"I wake at {A_WAKE} every day {CANARY_A_TYPED}."
)
B_TEXT = (
    f"{CANARY_B} Harbor Relay keeps the blue folder in the drawer. "
    f"I wake at {B_WAKE} every day {CANARY_B}."
)
#: The wake reading of each turn: a verbatim span of the turn text, which carries its own canary and
#: the clock value the typed perception parses out of the span.
A_STATED_SPAN = f"I wake at {A_WAKE} every day {CANARY_A_TYPED}"
B_STATED_SPAN = f"I wake at {B_WAKE} every day {CANARY_B}"
A_FACT = f"{CANARY_A_FACT} Harbor Relay keeps the green notebook on the shelf."
B_FACT = f"{CANARY_B} Harbor Relay keeps the blue folder in the drawer."
A_MERGED_TEXT = (
    f"{CANARY_A_MERGED} Harbor Relay Depot keeps the green notebook, the blue folder, "
    "and the complete winter inventory ledger on the top shelf near the loading bay door "
    "before the morning shift begins, and the depot staff checks every shelf label twice "
    "each evening before locking up."
)
A_SUMMARY = f"{CANARY_A_COMPRESSED} Harbor Relay keeps the green notebook on the shelf."
B_SUMMARY = f"{CANARY_B} Harbor Relay keeps the blue folder in the drawer."
A_TYPED_TEXT = f"{CANARY_A_TYPED} wake time 07:30"

#: The approved suggestion: its value is a number no other text or id here holds.
SUGGESTED_VALUE = 83920417
SUGGESTED_QUOTE = f"{CANARY_SUGGESTED} Harbor Relay stores {SUGGESTED_VALUE} brass seals"

_EPISODE_ID = re.compile(r"episode_id=([0-9a-fA-F-]{36})")


@dataclass
class RuntimeHarness:
    ctx: Any
    backend: str
    namespace: str
    script: Script
    holder_conflict: bool = True
    record_queries: bool = False


async def settle_recall(harness: RuntimeHarness) -> None:
    """Wait for the rewrite a recall starts in the background for a compressed memory.

    Until it lands the memory shows its compressed text, so the next reader's reply would
    depend on timing.
    """
    while tasks := list(harness.ctx.built.recall_service._rehydration_tasks):
        await asyncio.gather(*tasks)
        # Gathering finished tasks does not yield, and a task leaves the set in a loop callback.
        await asyncio.sleep(0)


def configure_environment(
    base_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, record_queries: bool
) -> None:
    for key, value in local_provider_environment(base_url).items():
        monkeypatch.setenv(key, value)
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MENHIR_STATE_DIR", str(state))
    monkeypatch.setenv("MENHIR_OAUTH_AS_DIR", str(tmp_path / "oauth"))
    monkeypatch.setenv("MENHIR_MCP_TELEMETRY_DB", str(tmp_path / "test_telemetry.db"))
    monkeypatch.setenv("MENHIR_RECALL_RERANK_AUTO_DOWNLOAD", "false")
    monkeypatch.setenv(
        "MENHIR_TELEMETRY_RECORD_RECALL_QUERIES", "true" if record_queries else "false"
    )


def build_settings(
    backend: str, base_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *,
    record_queries: bool,
) -> MemorySettings:
    configure_environment(base_url, tmp_path, monkeypatch, record_queries=record_queries)
    backend_settings: dict[str, Any] = {
        "graph_backend": "falkor" if backend == "falkor" else "neo4j",
    }
    if backend_settings["graph_backend"] == "neo4j":
        backend_settings["neo4j_uri"] = os.environ.get(
            "MENHIR_TEST_NEO4J_URI", "bolt://127.0.0.1:7688"
        )
        backend_settings["neo4j_user"] = os.environ.get("MENHIR_TEST_NEO4J_USER", "neo4j")
        backend_settings["neo4j_password"] = os.environ.get(
            "MENHIR_TEST_NEO4J_PASSWORD", "testpassword"
        )
    else:
        # The embedded FalkorDBLite sidecar owns the graph; Neo4j must never be dialled.
        backend_settings["falkor_db_path"] = str(tmp_path / "erasure.rdb")
        backend_settings["neo4j_uri"] = "bolt://127.0.0.1:1"
    return MemorySettings(
        local_llm_base_url=base_url,
        local_llm_embed_base_url=base_url,
        local_llm_chat_model="deterministic-chat",
        local_llm_embed_model="text-embedding-3-small",
        oauth_as_dir=str(tmp_path / "oauth"),
        canonical_self_binding_mode="off",
        inferred_self_mode="off",
        anchored_time_resolver_enabled=False,
        recall_rerank_enabled=False,
        recall_rerank_auto_download=False,
        # Benchmark mode disables only the scheduler and orphan recovery; reads and erase
        # are unchanged, and ingest still runs through the enrichment worker.
        benchmark_mode=True,
        # When on, reads store their query text, which only a namespace erase can clear.
        telemetry_record_recall_queries=record_queries,
        **backend_settings,
    )


def _mentions_a(prompt: str) -> bool:
    return A_TEXT in prompt or any(canary in prompt for canary in A_CANARIES)


def _schema_name(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    schema = (payload.get("response_format") or {}).get("json_schema") or {}
    return str(schema.get("name") or ""), dict(schema.get("schema") or {})


def _schema_default(schema: dict[str, Any], root: dict[str, Any] | None = None) -> Any:
    root = root or schema
    if "$ref" in schema:
        target: Any = root
        for part in str(schema["$ref"]).removeprefix("#/").split("/"):
            target = target[part]
        return _schema_default(target, root)
    if "anyOf" in schema:
        options = [item for item in schema["anyOf"] if item.get("type") != "null"]
        return _schema_default(options[0], root) if options else None
    kind = schema.get("type")
    if kind == "object" or "properties" in schema:
        return {
            key: _schema_default(value, root)
            for key, value in (schema.get("properties") or {}).items()
        }
    if kind == "array":
        return []
    if kind == "integer":
        return 0
    if kind == "number":
        return 0.0
    if kind == "boolean":
        return False
    if kind == "null":
        return None
    return ""


def _memory_from_prompt(prompt: str) -> tuple[str, str, str, str] | None:
    if CANARY_SUGGESTED in prompt:
        return SHARED_ENTITY, "Brass Seal", SUGGESTED_QUOTE, SUGGESTED_QUOTE
    if _mentions_a(prompt):
        return SHARED_ENTITY, A_UNIQUE_ENTITY, A_FACT, A_SUMMARY
    if CANARY_B in prompt:
        return SHARED_ENTITY, B_UNIQUE_ENTITY, B_FACT, B_SUMMARY
    return None


def _entities(memory: tuple[str, str, str, str]) -> list[dict[str, Any]]:
    source, target, fact, _summary = memory
    names = [source, target]
    if fact == A_FACT:
        names += [A_MERGED_ENTITY, A_ONLY_ENTITIES[1]]
    return [{"name": name, "entity_type_id": 0} for name in names]


def _edges(memory: tuple[str, str, str, str]) -> list[dict[str, Any]]:
    source, target, fact, _summary = memory
    edges = [{
        "source_entity_name": source,
        "target_entity_name": target,
        "relation_type": "HOLDS",
        "fact": fact,
        "episode_indices": [0],
    }]
    if fact == A_FACT:
        edges.append({
            "source_entity_name": A_MERGED_ENTITY,
            "target_entity_name": target,
            "relation_type": "HOLDS",
            "fact": A_MERGED_TEXT,
            "episode_indices": [0],
        })
        # An edge keeps the second A-only entity in the graph.
        edges.append({
            "source_entity_name": A_ONLY_ENTITIES[1],
            "target_entity_name": target,
            "relation_type": "LISTS",
            "fact": f"{CANARY_A_FACT} Amber Ledger lists the green notebook.",
            "episode_indices": [0],
        })
    return edges


def _structured_reply(call: Call) -> str:
    if call.payload.get("logprobs"):
        return "True"
    name, schema = _schema_name(call.payload)
    memory = _memory_from_prompt(call.prompt)
    if name in {"CombinedExtraction", "PatchedCombinedExtraction"}:
        if memory is None:
            return json.dumps({"extracted_entities": [], "edges": []})
        return json.dumps({"extracted_entities": _entities(memory), "edges": _edges(memory)})
    if name == "ExtractedEntities":
        return json.dumps({"extracted_entities": [] if memory is None else _entities(memory)})
    if name == "ExtractedEdges":
        edges = [] if memory is None else [
            {**edge, "valid_at": None, "invalid_at": None} for edge in _edges(memory)
        ]
        return json.dumps({"edges": edges})
    if name == "NodeResolutions":
        return json.dumps({"entity_resolutions": []})
    if name == "EdgeDuplicate":
        return json.dumps({"duplicate_facts": [], "contradicted_facts": []})
    if name == "EdgeDuplicateBatch":
        return json.dumps({
            "edge_resolutions": [
                {"request_id": 0, "duplicate_facts": [], "contradicted_facts": []}
            ]
        })
    if name == "EdgeTimestamps":
        return json.dumps({"valid_at": None, "invalid_at": None})
    if name == "BatchEdgeTimestamps":
        return json.dumps({"timestamps": [{"valid_at": None, "invalid_at": None}]})
    if name == "SummarizedEntities":
        if memory is None:
            return json.dumps({"summaries": []})
        source, target, _fact, summary = memory
        return json.dumps({
            "summaries": [
                {"name": source, "summary": summary},
                {"name": target, "summary": summary},
            ]
        })
    if name in {"Summary", "EntitySummary"}:
        return json.dumps({"summary": "" if memory is None else memory[3]})
    return json.dumps(_schema_default(schema))


def build_script(*extra_rules: Rule) -> Script:
    """Build the scripted provider; extra rules run before the Graphiti fallback."""
    rule = Rule("erasure-graph", "", _structured_reply, structured=True)
    return Script([*extra_rules, rule])


async def add_memory(
    ctx: Any, text: str, namespace: str, *, turn_evidence_uuid: str | None = None
) -> str:
    from menhir.mcp.tools.ingest.add_memory import AddMemoryTool

    receipt = await AddMemoryTool().endpoint(
        text=text, source="test", namespace=namespace, turn_evidence_uuid=turn_evidence_uuid
    )
    match = _EPISODE_ID.search(receipt)
    assert match, f"add_memory returned no episode_id: {receipt[:300]}"
    return match.group(1)


async def wait_ready(
    ctx: Any, episode_id: str, *, attempts: int = 300, delay: float = 0.2
) -> str:
    adapter = ctx.built.graph_adapter
    status: dict[str, Any] = {}
    state = None
    for _ in range(attempts):
        status = adapter.fetch_episode_processing(episode_id) or {}
        state = status.get("processing_state")
        if state in {"READY", "FAILED"}:
            break
        await asyncio.sleep(delay)
    assert state == "READY", (episode_id, state, status)
    # READY precedes the worker's last entity writes: wait until its queue is drained.
    await asyncio.wait_for(ctx.built.ingest_service._queue().join(), timeout=60)
    resolved = status.get("resolved_episode_uuid")
    assert resolved, status
    return str(resolved)


def _execute_read(ctx: Any, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    # Raw Cypher read only, through the repository built by start_runtime.
    return ctx.built.neo4j.execute(query, params=params)


def episode_contents(ctx: Any, namespace: str) -> dict[str, str]:
    rows = _execute_read(
        ctx,
        "MATCH (ep:Episodic) WHERE ep.group_id = $ns "
        "RETURN ep.uuid AS uuid, ep.content AS content",
        {"ns": namespace},
    )
    return {str(row["uuid"]): str(row.get("content") or "") for row in rows}


def namespace_facts(ctx: Any, namespace: str) -> list[str]:
    rows = _execute_read(
        ctx,
        "MATCH ()-[r:RELATES_TO]->() WHERE r.group_id = $ns RETURN r.fact AS fact",
        {"ns": namespace},
    )
    return [str(row.get("fact") or "") for row in rows]


def entity_properties(ctx: Any, uuid: str) -> dict[str, Any]:
    rows = _execute_read(
        ctx, "MATCH (e:Entity {uuid: $uuid}) RETURN properties(e) AS p", {"uuid": uuid}
    )
    return dict(rows[0]["p"]) if rows else {}
