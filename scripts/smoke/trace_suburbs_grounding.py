"""Definitive trace: where does suburbs→Chicago corruption occur?

Each trial uses a completely fresh namespace. Captures:
  1. Raw combined-extraction entities (names)
  2. Raw combined-extraction edge endpoints (entity names, not UUIDs)
  3. Node dedup decisions (per-entity: new vs merged, target name if merged)
  4. Pre-resolution UUID → resolved UUID map
  5. Edge endpoints after UUID remapping
  6. Final persisted graph state

Reports per-trial structured results and aggregate statistics.

Usage:
    python scripts/smoke/trace_suburbs_grounding.py [trials]
    OPENAI_CHAT_MODEL=gpt-4o-mini python scripts/smoke/trace_suburbs_grounding.py 20
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import os
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from dotenv import load_dotenv

MENHIR_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(MENHIR_ROOT / "src"))
load_dotenv(MENHIR_ROOT / ".env")

os.environ["NEO4J_URI"] = os.getenv("MENHIR_LME_NEO4J_URI", "bolt://localhost:7694")
os.environ["NEO4J_PASSWORD"] = os.environ.get("MENHIR_BENCH_NEO4J_PASSWORD", "")
os.environ["GRAPHITI_LLM_PROVIDER"] = "openai"
os.environ["MEMORY_GRAPHITI_PROVIDER"] = "openai"
os.environ["LLM_CHAT_PROVIDER"] = "openai"
os.environ["MEMORY_CHAT_PROVIDER"] = "openai"
os.environ["OPENAI_CHAT_MODEL"] = os.getenv("OPENAI_CHAT_MODEL", "gpt-4o-mini")
os.environ.setdefault("OPENAI_EMBED_MODEL", "text-embedding-3-small")

from graphiti_core.graphiti_types import GraphitiClients  # noqa: E402
from graphiti_core.llm_client import LLMClient, LLMRuntime, LLMTransport  # noqa: E402
from graphiti_core.llm_client.config import DEFAULT_MAX_TOKENS, ModelSize  # noqa: E402

# Suppress noisy loggers, keep our trace and graphiti extraction/dedup
logging.basicConfig(level=logging.WARNING, format="%(name)s %(levelname)s %(message)s")
logging.getLogger("trace").setLevel(logging.INFO)

trace_log = logging.getLogger("trace")


class _RecordingModelClient(LLMClient):
    """Fake model client under the runtime: records each request, then asks production's client.

    Graphiti 1.0.1 routes every prompt through ``clients.complete_prompt`` ->
    ``clients.llm_runtime`` -> the model client's ``generate_response``, so this public entry is
    the only place the request exists. The real client's own ``generate_response`` runs, which
    applies the 1.0.1 framing (schema, language instruction, retries) once, exactly as at ingest.
    """

    def __init__(self, inner: LLMClient, calls: list[dict[str, Any]]) -> None:
        super().__init__(inner.config)
        self._inner = inner
        self._calls = calls

    async def generate_response(
        self,
        messages: list[Any],
        response_model: Any = None,
        max_tokens: int | None = None,
        model_size: ModelSize = ModelSize.medium,
        prompt_name: str | None = None,
        *,
        attribute_extraction: bool = False,
        model: str | None = None,
    ) -> dict[str, Any]:
        response = await self._inner.generate_response(
            messages,
            response_model,
            max_tokens,
            model_size,
            prompt_name,
            attribute_extraction=attribute_extraction,
            model=model,
        )
        # ``messages`` is the list production framed in place, so this is what was sent.
        self._calls.append({
            "prompt_name": prompt_name or "",
            "response_model": getattr(response_model, "__name__", ""),
            "messages": [getattr(message, "content", "") for message in messages],
            "response": copy.deepcopy(response),
        })
        return response

    async def _generate_response(
        self,
        messages: list[Any],
        response_model: Any = None,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        model_size: ModelSize = ModelSize.medium,
        *,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Never reached: the probe routes ``generate_response`` to the real client."""
        raise NotImplementedError


def _tracing_clients(clients: GraphitiClients, calls: list[dict[str, Any]]) -> GraphitiClients:
    """A ``GraphitiClients`` whose runtime routes every request through the recording client.

    Built the way ``tests/_graphiti_clients.py`` builds its fakes: a real ``LLMRuntime`` over an
    ``LLMTransport`` around the fake model client. Production builds its runtime the same way
    (one default model, no routes or prompt overrides), so nothing else about the request changes.
    """
    base_model = clients.llm_runtime.model
    probe = _RecordingModelClient(base_model.transport.client, calls)
    transport = LLMTransport(probe, models=[base_model.id])
    runtime = LLMRuntime(model=transport.model(base_model.id, max_tokens=base_model.max_tokens))
    return clients.model_copy(update={"llm_runtime": runtime})


@dataclass
class EdgeTrace:
    source_entity_name: str
    target_entity_name: str
    fact: str
    source_uuid_pre: str = ""
    target_uuid_pre: str = ""
    source_uuid_post: str = ""
    target_uuid_post: str = ""
    source_resolved_name: str = ""
    target_resolved_name: str = ""


@dataclass
class TrialResult:
    trial: int
    namespace: str
    model: str
    temperature: float | None = None

    # Step 1: raw combined extraction output
    raw_extracted_entities: list[str] = field(default_factory=list)
    raw_extracted_edges: list[dict] = field(default_factory=list)
    orphaned_entities: list[str] = field(default_factory=list)

    # Step 2: node dedup
    dedup_decisions: list[dict] = field(default_factory=list)
    uuid_map: dict[str, str] = field(default_factory=dict)

    # Step 3: edge remapping
    edge_traces: list[dict] = field(default_factory=list)

    # Step 3b: edge invalidation
    invalidation_traces: list[dict] = field(default_factory=list)

    # Step 4: final graph
    final_entities: list[str] = field(default_factory=list)
    final_edges: list[dict] = field(default_factory=list)
    suburb_entity_exists: bool = False
    suburb_edge_correct: bool = False
    chicago_edge_expired: bool = False
    verdict: str = ""  # PASS, FAIL_A (extraction), FAIL_B (resolution), FAIL_C (invalidation), FAIL_OTHER


async def run_trial(trial_num: int, total: int) -> TrialResult:
    """Run one complete ingestion trial in a fresh namespace."""
    from menhir.config import MemorySettings
    from menhir.core import build_memory_services, prepare_memory_runtime
    from menhir.domain import IngestStatus, new_session

    namespace = f"grounding-trace-{uuid4().hex[:8]}"
    result = TrialResult(
        trial=trial_num,
        namespace=namespace,
        model=os.environ["OPENAI_CHAT_MODEL"],
    )

    settings = MemorySettings.from_env()
    built = build_memory_services(settings)
    await prepare_memory_runtime(built)

    # Capture actual temperature from the graphiti LLM client
    try:
        result.temperature = built.graphiti_client.client.llm_client.temperature
    except AttributeError:
        pass

    session = new_session("grounding-trace", session_id=namespace)

    # Build episode list (same as bench fixture)
    episodes_text = ["My friend Rachel lives in Chicago."]
    episodes_text.extend(f"Thanks for the information. Turn {i}." for i in range(12))
    episodes_text.append("Miami Beach sounds fun, but I've been there before.")
    episodes_text.append("I'm thinking of somewhere more relaxed.")
    episodes_text.append(
        "My friend Rachel actually just moved back to the suburbs again,"
        " so I was thinking of somewhere not too far from a major city."
    )
    episodes_text.append("Any suggestions?")

    # --- Instrument the model client under the runtime (the request 1.0.1 actually sends) ---
    # `clients.complete_prompt` -> `clients.llm_runtime` -> the model client's `generate_response`
    # is the only path a prompt takes, so the fake model client below records the real request.
    graphiti = built.graphiti_client.client
    production_clients = graphiti.clients
    calls: list[dict[str, Any]] = []
    graphiti.clients = _tracing_clients(production_clients, calls)

    captured_raw: dict[str, Any] = {}

    # --- Instrument the combined extraction result (Menhir's own call site) ---
    import menhir.infrastructure.graphiti_extraction_policy_clients as _policy_mod
    _orig_extract_combined = _policy_mod.extract_nodes_and_edges

    async def _instrumented_extract_combined(clients, episode, previous_episodes, **kwargs):
        first_call = len(calls)
        nodes, edges, idx_map = await _orig_extract_combined(
            clients, episode, previous_episodes, **kwargs
        )
        ep_list = episode if isinstance(episode, list) else [episode]
        content = ep_list[0].content if ep_list else ""
        if "suburb" in (content or "").lower():
            # Only this extraction's calls: later prompts repeat the suburbs text as context.
            captured_raw["llm_raw"] = _combined_extraction_response(calls[first_call:])
            captured_raw["returned_nodes"] = [n.name for n in nodes]
            captured_raw["returned_edges"] = [
                {
                    "source_name": _get_node_name(e.source_node_uuid, nodes),
                    "target_name": _get_node_name(e.target_node_uuid, nodes),
                    "fact": e.fact,
                    "source_uuid": e.source_node_uuid,
                    "target_uuid": e.target_node_uuid,
                }
                for e in edges
            ]
        return nodes, edges, idx_map

    _policy_mod.extract_nodes_and_edges = _instrumented_extract_combined

    # --- Instrument node resolution (graphiti.py holds this reference for add_episode) ---
    import graphiti_core.graphiti as _g_mod
    _orig_resolve = _g_mod.resolve_extracted_nodes

    captured_dedup: dict[str, Any] = {}

    async def _instrumented_resolve(clients, extracted_nodes, *args, **kwargs):
        episode = args[0] if args else kwargs.get("episode")
        nodes, uuid_map, dup_pairs = await _orig_resolve(
            clients, extracted_nodes, *args, **kwargs
        )
        ep_content = getattr(episode, "content", "") or ""
        if "suburb" in ep_content.lower():
            captured_dedup["extracted"] = [(n.uuid, n.name) for n in extracted_nodes]
            captured_dedup["resolved"] = [(n.uuid, n.name) for n in nodes]
            captured_dedup["uuid_map"] = dict(uuid_map)
            captured_dedup["merges"] = [(ext.name, res.name) for ext, res in dup_pairs]
        return nodes, uuid_map, dup_pairs

    _g_mod.resolve_extracted_nodes = _instrumented_resolve

    # --- Instrument edge pointer resolution (1.0.1: resolve_edge_pointers(edges, uuid_map)) ---
    _orig_resolve_ptrs = _g_mod.resolve_edge_pointers

    captured_edge_remap: list[dict[str, Any]] = []

    def _instrumented_resolve_ptrs(edges, uuid_map):
        pre_state = {
            e.uuid: (e.source_node_uuid, e.target_node_uuid)
            for e in edges
            if _is_relevant_fact(e.fact)
        }
        result = _orig_resolve_ptrs(edges, uuid_map)
        for e in edges:
            pre = pre_state.get(e.uuid)
            if pre is None:
                continue
            captured_edge_remap.append({
                "fact": e.fact,
                "source_pre": pre[0],
                "target_pre": pre[1],
                "source_post": e.source_node_uuid,
                "target_post": e.target_node_uuid,
                "source_changed": pre[0] != e.source_node_uuid,
                "target_changed": pre[1] != e.target_node_uuid,
            })
        return result

    _g_mod.resolve_edge_pointers = _instrumented_resolve_ptrs

    # --- Instrument edge invalidation ---
    # 1.0.1 has no per-edge `resolve_extracted_edge` on the ingest path: `resolve_extracted_edges`
    # decides the dedupe/invalidation question (`decide_edge_against_candidates`, module global) and
    # then dates the edge and applies the contradiction with `apply_temporal_invalidation_with_hooks`.
    import graphiti_core.utils.maintenance.edge_operations as _eo_mod
    _orig_invalidation = _eo_mod.apply_temporal_invalidation_with_hooks

    captured_invalidation: list[dict[str, Any]] = []

    async def _instrumented_invalidation(
        resolved_edge, invalidation_candidates, extracted_edge, episode, **kwargs
    ):
        invalidated = await _orig_invalidation(
            resolved_edge, invalidation_candidates, extracted_edge, episode, **kwargs
        )
        if _is_relevant_fact(extracted_edge.fact):
            captured_invalidation.append({
                "new_fact": extracted_edge.fact,
                "new_src": extracted_edge.source_node_uuid,
                "new_tgt": extracted_edge.target_node_uuid,
                "resolved_fact": resolved_edge.fact,
                "resolved_expired": _edge_is_ended(resolved_edge),
                "candidates": [
                    {
                        "fact": e.fact,
                        "src": e.source_node_uuid,
                        "tgt": e.target_node_uuid,
                        "expired": _edge_is_ended(e),
                    }
                    for e in invalidation_candidates
                ],
                "chicago_in_candidates": any(
                    "chicago" in (e.fact or "").lower() for e in invalidation_candidates
                ),
                "invalidated_facts": [
                    {"fact": e.fact, "src": e.source_node_uuid, "tgt": e.target_node_uuid}
                    for e in invalidated
                ],
            })
        return invalidated

    _eo_mod.apply_temporal_invalidation_with_hooks = _instrumented_invalidation

    try:
        for i, ep_text in enumerate(episodes_text):
            r = await built.ingest_service.ingest_episode(
                episode=ep_text, session=session,
                source="grounding-trace", namespace=namespace, role="user",
            )
            if r.status is not IngestStatus.INGESTED:
                trace_log.warning("Episode %d status: %s", i, r.status.value)

        raw = captured_raw.get("llm_raw") or {}
        result.raw_extracted_entities = [
            ent.get("name", "") for ent in raw.get("extracted_entities") or []
        ]
        result.raw_extracted_edges = [
            {
                "source": edge.get("source_entity_name", ""),
                "target": edge.get("target_entity_name", ""),
                "fact": edge.get("fact", ""),
            }
            for edge in raw.get("edges") or []
        ]
        if "returned_nodes" in captured_raw:
            result.orphaned_entities = sorted(
                set(result.raw_extracted_entities) - set(captured_raw["returned_nodes"])
            )

        if captured_dedup:
            result.dedup_decisions = [
                {"extracted": ext_name, "resolved_to": res_name,
                 "was_merged": ext_uuid != res_uuid}
                for (ext_uuid, ext_name), (res_uuid, res_name)
                in zip(
                    captured_dedup.get("extracted", []),
                    captured_dedup.get("resolved", []),
                )
            ]
            result.uuid_map = captured_dedup.get("uuid_map", {})

        result.edge_traces = captured_edge_remap
        result.invalidation_traces = captured_invalidation

        # Query final graph state
        entities = built.neo4j.execute(
            "MATCH (n:Entity {group_id: $ns}) WHERE n.name <> 'Admission granted: remote-api claimed user' "
            "RETURN n.name AS name ORDER BY n.name",
            params={"ns": namespace},
        )
        result.final_entities = [e["name"] for e in entities]

        edges = built.neo4j.execute(
            "MATCH (a:Entity {group_id: $ns})-[r:RELATES_TO]->(b:Entity) "
            "RETURN a.name AS src, b.name AS tgt, r.fact AS fact, "
            "r.invalid_at AS inv, r.expired_at AS exp",
            params={"ns": namespace},
        )
        result.final_edges = [
            {"src": e["src"], "tgt": e["tgt"], "fact": e["fact"],
             "expired": bool(e.get("inv") or e.get("exp"))}
            for e in edges
        ]

        # Evaluate verdict
        result.suburb_entity_exists = any("suburb" in e.lower() for e in result.final_entities)
        result.suburb_edge_correct = any(
            "suburb" in e["fact"].lower() and "suburb" in e["tgt"].lower() and not e["expired"]
            for e in result.final_edges
        )
        result.chicago_edge_expired = all(
            e["expired"] for e in result.final_edges
            if e["tgt"].lower() == "chicago"
        )

        if result.suburb_entity_exists and result.suburb_edge_correct and result.chicago_edge_expired:
            result.verdict = "PASS"
        elif not any("suburb" in e.lower() for e in result.raw_extracted_entities):
            result.verdict = "FAIL_A_NOT_EXTRACTED"
        elif any("suburb" in e.lower() for e in result.orphaned_entities):
            result.verdict = "FAIL_A_ORPHANED"
        elif not any("suburb" in e.get("target", "").lower() for e in result.raw_extracted_edges):
            result.verdict = "FAIL_A_WRONG_EDGE_TARGET"
        elif any(d.get("was_merged") and "suburb" in d.get("extracted", "").lower()
                 for d in result.dedup_decisions):
            result.verdict = "FAIL_B_DEDUP_MERGED"
        elif any(e.get("target_changed") for e in result.edge_traces):
            result.verdict = "FAIL_B_UUID_REMAP"
        elif not result.suburb_entity_exists:
            result.verdict = "FAIL_UNKNOWN_NO_ENTITY"
        elif not result.suburb_edge_correct:
            result.verdict = "FAIL_UNKNOWN_BAD_EDGE"
        elif not result.chicago_edge_expired:
            # Suburb entity + edge correct, but Chicago edge not expired.
            # Classify based on invalidation trace data.
            inv = result.invalidation_traces
            suburbs_inv = [t for t in inv if "suburb" in t.get("new_fact", "").lower()]
            if not suburbs_inv:
                result.verdict = "FAIL_C_NO_INVALIDATION_TRACE"
            elif not any(t.get("chicago_in_candidates") for t in suburbs_inv):
                result.verdict = "FAIL_C_CHICAGO_NOT_CANDIDATE"
            elif any(t.get("candidates") for t in suburbs_inv):
                result.verdict = "FAIL_C_CONTRADICTION_FOUND_BUT_NOT_EXPIRED"
            else:
                result.verdict = "FAIL_C_LLM_MISSED_CONTRADICTION"
        else:
            result.verdict = "FAIL_OTHER"

    finally:
        # Cleanup
        if namespace.startswith("grounding-trace-"):
            built.neo4j.execute(
                "MATCH (n) WHERE n.group_id = $ns DETACH DELETE n",
                params={"ns": namespace},
            )
        # Restore patched functions and the production clients bundle
        _policy_mod.extract_nodes_and_edges = _orig_extract_combined
        _g_mod.resolve_extracted_nodes = _orig_resolve
        _g_mod.resolve_edge_pointers = _orig_resolve_ptrs
        _eo_mod.apply_temporal_invalidation_with_hooks = _orig_invalidation
        graphiti.clients = production_clients

        await built.ingest_service.shutdown()
        await built.recall_service.shutdown()
        await built.graphiti_client.client.close()
        built.neo4j.close()

    return result


def _get_node_name(uuid: str, nodes: list) -> str:
    for n in nodes:
        if n.uuid == uuid:
            return n.name
    return f"<unknown:{uuid[:8]}>"


def _is_relevant_fact(fact: str | None) -> bool:
    """True for the facts this trace follows (the suburbs fact and the Chicago facts)."""
    lowered = (fact or "").lower()
    return "suburb" in lowered or "chicago" in lowered


def _edge_is_ended(edge: Any) -> bool:
    return bool(getattr(edge, "expired_at", None) or getattr(edge, "invalid_at", None))


def _combined_extraction_response(calls: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The last combined-extraction reply among ``calls``."""
    for call in reversed(calls):
        if call["response_model"] == "CombinedExtraction" and isinstance(call["response"], dict):
            return call["response"]
    return None


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Trace one grounding failure end to end, each trial in a fresh namespace: raw "
            "combined-extraction reply, node dedup, edge pointer remap, edge invalidation and "
            "final graph state."
        ),
    )
    parser.add_argument(
        "trials", nargs="?", type=int, default=5, help="number of trials (default: 5)"
    )
    return parser.parse_args(argv)


async def main() -> None:
    trials = _parse_args(sys.argv[1:]).trials

    trace_log.info("Model: %s", os.environ["OPENAI_CHAT_MODEL"])
    trace_log.info("Trials: %d (each in fresh namespace)", trials)

    results: list[TrialResult] = []
    for i in range(trials):
        trace_log.info("--- Trial %d/%d ---", i + 1, trials)
        r = await run_trial(i + 1, trials)
        results.append(r)

        # Print per-trial summary
        raw_edge_targets = [e.get("target", "") for e in r.raw_extracted_edges]
        trace_log.info(
            "  raw_entities=%s  raw_edge_targets=%s  orphaned=%s  verdict=%s",
            r.raw_extracted_entities,
            raw_edge_targets,
            r.orphaned_entities,
            r.verdict,
        )
        if r.verdict != "PASS":
            trace_log.info("  final_entities=%s", r.final_entities)
            trace_log.info("  final_edges=%s", r.final_edges)
            if r.edge_traces:
                trace_log.info("  edge_remap=%s", r.edge_traces)
            # Invalidation trace detail for FAIL_C verdicts
            if r.verdict.startswith("FAIL_C") and r.invalidation_traces:
                for inv in r.invalidation_traces:
                    if "suburb" in inv.get("new_fact", "").lower():
                        trace_log.info("  inv_new_fact=%s", inv["new_fact"])
                        trace_log.info("  inv_chicago_in_candidates=%s", inv.get("chicago_in_candidates"))
                        trace_log.info("  inv_candidates=%d",
                                       len(inv.get("candidates", [])))
                        for c in inv.get("candidates", []):
                            trace_log.info("    candidate: %s", c["fact"][:80])
                        trace_log.info("  inv_invalidated=%s",
                                       [e["fact"][:60] for e in inv.get("invalidated_facts", [])])

    # Aggregate
    verdicts = {}
    for r in results:
        verdicts[r.verdict] = verdicts.get(r.verdict, 0) + 1

    trace_log.info("")
    trace_log.info("=" * 60)
    trace_log.info("AGGREGATE (%d trials, model=%s, temperature=%s)",
                   trials, results[0].model if results else "?",
                   results[0].temperature if results else "?")
    trace_log.info("=" * 60)
    for verdict, count in sorted(verdicts.items()):
        pct = count / trials * 100
        trace_log.info("  %-30s %3d/%d (%.0f%%)", verdict, count, trials, pct)

    # Dump full results to file
    output_path = MENHIR_ROOT / "results" / "suburbs_grounding_trace.json"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps([asdict(r) for r in results], indent=2, default=str),
        encoding="utf-8",
    )
    trace_log.info("Full results: %s", output_path)


if __name__ == "__main__":
    asyncio.run(main())
