"""Writers that create the erasure read-path memories through the product paths.

Every memory is written in the context of its user turn, so one memory id covers all its read
paths: the turn is recorded with ``adapter.record_turn_evidence`` and ``add_memory`` takes its
``turn_evidence_uuid``, which draws the episode's ``ADMITTED_ON`` edge to that :TurnEvidence, so
the typed assertion perceived from the turn is anchored on the very turn that an episode erase
retracts (``episode_lifecycle_twins.erasure_evidence_uuids``). The typed read runs through
``run_scalar_consolidation`` with a stub model in place of the runtime's scripted provider, and the
View is rebuilt with ``scalar_state_service().rebuild_scalar_projections``.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from functools import partial
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.telemetry import default_telemetry_db_path
from menhir.services.lifecycle_service import LifecycleService
from menhir.services.merge_coordinator import MergeCoordinator
from menhir.services.scalar_consolidation import (
    ScalarConsolidationConfig,
    run_scalar_consolidation,
)
from tests._erasure_read_paths import (
    A_CANARIES,
    A_MERGED_ENTITY,
    A_ONLY_ENTITIES,
    A_STATED_SPAN,
    A_SUMMARY,
    A_TEXT,
    A_WAKE,
    B_STATED_SPAN,
    B_SUMMARY,
    B_TEXT,
    B_WAKE,
    CANARY_A_TYPED,
    CANARY_B,
    SHARED_ENTITY,
    WAKE_ATTRIBUTE,
    RuntimeHarness,
    add_memory,
    entity_properties,
    wait_ready,
)
from tests.e2e._harness.scripted_provider import Call, Rule

COMPRESS_MARKER = "You are a memory compression assistant."
TYPED_PERCEIVER_VERSION = "0.2.0"

#: Each turn's wake reading: its verbatim stated span, the clock value in it and its world-time date.
#: B is dated earlier than A, so A heads the shared View until A's turn is erased.
_WAKE_READINGS = (
    (B_STATED_SPAN, B_WAKE, "2025-07-01"),
    (A_STATED_SPAN, A_WAKE, "2025-07-02"),
)


def _requests_a(prompt: str) -> bool:
    return A_TEXT in prompt or any(canary in prompt for canary in A_CANARIES)


def _compression_reply(call: Call) -> str:
    return A_SUMMARY if _requests_a(call.prompt) else B_SUMMARY


def compression_rules() -> tuple[Rule, ...]:
    """Rules for the compression call; passed as extra rules ahead of the catch-all."""
    return (Rule("erasure-compress", COMPRESS_MARKER, _compression_reply),)


@dataclass(frozen=True)
class WriteIds:
    episode_a: str
    episode_b: str
    twin_a: str
    twin_b: str
    holder_uuid: str
    merged_uuid: str
    turn_a: str
    turn_b: str
    assertion_a: str
    assertion_b: str
    view_uuids: tuple[str, ...]
    subject_uuid: str

def _entity_uuid(ctx: Any, namespace: str, name: str) -> str:
    rows = ctx.built.neo4j.execute(
        "MATCH (e:Entity {group_id: $ns, name: $name}) RETURN e.uuid AS uuid",
        params={"ns": namespace, "name": name},
    )
    uuids = sorted(str(row["uuid"]) for row in rows)
    assert len(uuids) == 1, (name, uuids)
    return uuids[0]


def _age_last_accessed(ctx: Any, uuid: str) -> None:
    # Raw write: compression only fires on a node idle longer than its type's compress_days.
    ctx.built.neo4j.execute(
        "MATCH (e:Entity {uuid: $uuid}) SET e.last_accessed = $old",
        params={"uuid": uuid, "old": "2020-01-01T00:00:00+00:00"},
    )


async def write_all(harness: RuntimeHarness) -> WriteIds:
    ctx = harness.ctx
    adapter = ctx.built.graph_adapter
    turn_b = await asyncio.to_thread(_record_turn, ctx, B_TEXT, harness.namespace)
    episode_b = await add_memory(ctx, B_TEXT, harness.namespace, turn_evidence_uuid=turn_b)
    twin_b = await wait_ready(ctx, episode_b)
    turn_a = await asyncio.to_thread(_record_turn, ctx, A_TEXT, harness.namespace)
    episode_a = await add_memory(ctx, A_TEXT, harness.namespace, turn_evidence_uuid=turn_a)
    twin_a = await wait_ready(ctx, episode_a)

    holder_uuid = _entity_uuid(ctx, harness.namespace, SHARED_ENTITY)
    merged_uuid = _entity_uuid(ctx, harness.namespace, A_MERGED_ENTITY)

    journal = GraphOperationsJournal(db_path=default_telemetry_db_path())
    coordinator = MergeCoordinator(graph_adapter=adapter, journal=journal)
    # Off the event loop, as in the product: the merge waits on a graph fence lock.
    approve = partial(
        coordinator.approve_merge,
        survivor_uuid=holder_uuid, absorbed_uuid=merged_uuid, similarity=0.99,
    )
    merge = await asyncio.to_thread(approve)
    if merge.get("reason") == "PROTECTED_CONFLICT":
        # Ingest flagged the pair as a conflict (seen on Neo4j): keep both, then merge.
        group = entity_properties(ctx, holder_uuid)["conflict_group_id"]
        await asyncio.to_thread(
            adapter.resolve_conflict_group, group, "keep_both", namespace=harness.namespace
        )
        merge = await asyncio.to_thread(approve)
    assert merge.get("merged") == 1, merge

    # Compression needs a PERSISTENT ACTIVE node; promotion is the product path.
    promoted = await asyncio.to_thread(adapter.promote_to_persistent, [holder_uuid])
    assert holder_uuid in promoted, promoted
    _age_last_accessed(ctx, holder_uuid)

    node = entity_properties(ctx, holder_uuid)
    state = adapter.fetch_rehydration_state(holder_uuid)
    candidate = {
        "content": node.get("content"),
        "summary": node.get("summary"),
        "type": node.get("type") or "SEMANTIC",
        "fence_key": state["fence_key"],
        "fence_epoch": state["fence_epoch"],
    }
    lifecycle = LifecycleService(
        graph_adapter=adapter,
        graphiti_client=None,
        llm=ctx.built.llm,
    )
    compressed, _failures = await lifecycle._compress_candidate(candidate, holder_uuid, 0)
    assert compressed, (node, state)
    assert entity_properties(ctx, holder_uuid).get("freshness") == "COMPRESSED"
    # The A-only pair puts an A-only name first in review_inbox, which labels a group with one name.
    # The holder's conflict group gives the flagged readers its compressed content, but with the
    # holder in an unresolved conflict recall hides its fact and merged text: the False case covers
    # recall and the True case covers the compressed text in the flagged readers.
    names = ("Harbor Relay", "Blue Folder", *A_ONLY_ENTITIES)
    nodes = [_entity_uuid(ctx, harness.namespace, name) for name in names]
    pairs = [nodes[2:]]
    if harness.holder_conflict:
        pairs.insert(0, nodes[:2])
    for left, right in pairs:
        await asyncio.to_thread(
            adapter.set_conflict, left, right, str(uuid4()), initial_status="unresolved"
        )

    # Startup gives an untyped entity this type; without it memory://type lists none of them.
    ctx.built.neo4j.execute(
        "MATCH (n:Entity {group_id: $ns}) SET n.type = coalesce(n.type, 'SEMANTIC')",
        params={"ns": harness.namespace},
    )

    # Off the event loop: the run's schema statements wait on the runtime's own transactions.
    await asyncio.to_thread(_perceive_wake_readings, adapter, harness.namespace)
    assertions = typed_assertions(ctx, harness.namespace)
    assertion_a = _anchored(assertions, turn_a, CANARY_A_TYPED)
    assertion_b = _anchored(assertions, turn_b, CANARY_B)
    subject_uuid = assertion_a["subject_uuid"]
    assert subject_uuid and assertion_b["subject_uuid"] == subject_uuid, assertions
    await asyncio.to_thread(
        adapter.scalar_state_service().rebuild_scalar_projections,
        subject_uuid, namespace=harness.namespace,
    )
    counter_view = await asyncio.to_thread(
        _write_a_counter, adapter, harness.namespace, turn_a
    )
    assert counter_view.get("uuid"), counter_view

    return WriteIds(
        episode_a=episode_a,
        episode_b=episode_b,
        twin_a=twin_a,
        twin_b=twin_b,
        holder_uuid=holder_uuid,
        merged_uuid=merged_uuid,
        turn_a=turn_a,
        turn_b=turn_b,
        assertion_a=assertion_a["id"],
        assertion_b=assertion_b["id"],
        view_uuids=tuple(str(view["view"]) for view in scalar_state_views(ctx, subject_uuid)),
        subject_uuid=subject_uuid,
    )


def _write_a_counter(
    adapter: MemoryGraphAdapter, namespace: str, evidence: str
) -> dict[str, Any]:
    """A counter View on A's evidence, so erasing A blanks it."""
    return adapter.record_counter(
        subject="user",
        counter=f"counter {CANARY_A_TYPED}",
        value=1,
        namespace=namespace,
        episode_uuids=[evidence],
        read_epoch=int(adapter.read_gate_fence(namespace).epoch),
        valid_at="2025-07-02T00:00:00+00:00",
    )


def _perceive_wake_readings(adapter: MemoryGraphAdapter, namespace: str) -> None:
    """Run the product typed-scalar runner over the namespace's user turns."""
    run_scalar_consolidation(
        adapter,
        scalar_targets=[namespace],
        namespaces=[namespace],
        counting_llm=_TypedModel(),
        build_episodes=_episodes,
        k=1,
        threshold=1.0,
        call_budget=None,
        embed=None,
        config=ScalarConsolidationConfig(perceiver_version=TYPED_PERCEIVER_VERSION),
    )


def _record_turn(ctx: Any, text: str, namespace: str) -> str:
    """Record the user turn a memory is written in the context of; returns its turn id."""
    evidence = ctx.built.graph_adapter.record_turn_evidence(
        text=text, role="user", namespace=namespace
    )
    turn_id = str(evidence.get("turn_id") or "")
    assert turn_id, evidence
    return turn_id


def _episodes(rows: list[dict[str, Any]]) -> list[SimpleNamespace]:
    """The scalar page's rows as the episode objects the typed perception reads."""
    return [SimpleNamespace(uuid=str(r["uuid"]), content=str(r["content"])) for r in rows]


class _TypedModel:
    """Answers the typed-scalar prompt with one wake reading per turn the prompt carries."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, system: str, user: str) -> str:
        self.calls += 1
        said = sorted(
            (spec for spec in _WAKE_READINGS if spec[0] in user),
            key=lambda spec: user.index(spec[0]),
        )
        return json.dumps([
            {
                "episode": index,
                "subject": "user",
                "attribute": WAKE_ATTRIBUTE,
                "scope": "",
                "value_kind": "clock_time",
                "unit": "",
                "operation": "absolute",
                "value": value,
                "when": when,
                "stated_span": span,
            }
            for index, (span, value, when) in enumerate(said)
        ])


def typed_assertions(ctx: Any, namespace: str) -> list[dict[str, str]]:
    """Every :TypedAssertion of the namespace, with the turn it is anchored on."""
    rows = ctx.built.neo4j.execute(
        "MATCH (a:TypedAssertion {namespace: $ns}) "
        "RETURN a.assertion_id AS id, a.episode_uuid AS anchor, a.stated_span AS span, "
        "a.attribute AS attribute, a.subject_uuid AS subject_uuid",
        params={"ns": namespace},
    )
    return [
        {
            "id": str(row.get("id") or ""),
            "anchor": str(row.get("anchor") or ""),
            "span": str(row.get("span") or ""),
            "attribute": str(row.get("attribute") or ""),
            "subject_uuid": str(row.get("subject_uuid") or ""),
        }
        for row in rows
    ]


def scalar_state_views(ctx: Any, subject_uuid: str) -> list[dict[str, Any]]:
    """Current scalar_state Views of one subject and the assertions linked to each."""
    rows = ctx.built.neo4j.execute(
        "MATCH (v:Entity {view_kind: 'scalar_state', view_subject_uuid: $u}) "
        "WHERE coalesce(v.view_current, true) "
        "OPTIONAL MATCH (v)-[:CURRENT_ANCHOR|CONTRIBUTED_TO|SUPERSEDED_ANCHOR]"
        "->(a:TypedAssertion) "
        "RETURN v.uuid AS view, v.ss_attribute AS attribute, v.ss_value AS value, "
        "collect(DISTINCT a.assertion_id) AS contributors",
        params={"u": subject_uuid},
    )
    return [
        {
            "view": str(row.get("view") or ""),
            "attribute": str(row.get("attribute") or ""),
            "value": row.get("value"),
            "contributors": [str(c) for c in row.get("contributors") or [] if c],
        }
        for row in rows
    ]


def _anchored(rows: list[dict[str, str]], turn: str, canary: str) -> dict[str, str]:
    """The one assertion read from `turn` whose stated span carries `canary`."""
    matches = [row for row in rows if row["anchor"] == turn and canary in row["span"]]
    assert len(matches) == 1, (turn, canary, rows)
    return matches[0]
