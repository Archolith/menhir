"""The approved suggestion of the erasure read-path test, staged and approved with the MCP tools.

An approval copies the suggestion's words into a :TurnEvidence, typed assertions and a View. A
suggestion that names its subject by a mention also stores them as an ingested memory, which
enrichment turns into a second episode, entities and facts.
"""

from __future__ import annotations

import asyncio
import re
import uuid as uuidlib
from dataclasses import dataclass
from typing import Any

from menhir.domain.candidate_write import TURN_ID_NAMESPACE
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.tools.ingest.add_candidate import AddCandidateTool
from menhir.mcp.tools.ingest.review_candidate import ReviewCandidateTool
from tests._erasure_read_paths import (
    CANARY_SUGGESTED,
    SHARED_ENTITY,
    SUGGESTED_QUOTE,
    SUGGESTED_VALUE,
    RuntimeHarness,
    wait_ready,
)
from tests._erasure_read_paths_readers import MCP_READERS
from tests._erasure_read_paths_writers import WriteIds

#: Readers that must return both the words and the value before the erase, by suggestion form.
_BOTH_FORMS = {
    "mcp:get_scalar_view_items", "mcp:list_namespace_memories",
    "rest:scalar_authority_contributors", "rest:scalar_view_items",
}
SUGGESTION_READERS: dict[str, set[str]] = {
    "entity": _BOTH_FORMS,
    "mention": _BOTH_FORMS | {
        "mcp:get_entity_profile", "mcp:get_provenance", "mcp:recall_history",
        "mcp:recall_memories", "mcp:recall_timeline", "rest:entity_profile", "rest:recall",
    },
}


@dataclass(frozen=True)
class Suggestion:
    candidate: str
    #: The id a user would erase: the enriched memory of the mention form, else the evidence turn.
    evidence: str


async def review_reply(harness: RuntimeHarness, candidate: str) -> str:
    """What review_candidate answers to an approval, a refusal included."""
    try:
        return await ReviewCandidateTool().endpoint(
            candidate, "approve", namespace=harness.namespace
        )
    except McpToolRefusal as refusal:
        return str(refusal)


async def approve_suggestion(harness: RuntimeHarness, ids: WriteIds, form: str) -> Suggestion:
    """Stage a suggestion about the shared entity, show it is listed, and approve it."""
    subject: dict[str, Any] = (
        {"entity_uuid": ids.holder_uuid}
        if form == "entity"
        else {"mention": SHARED_ENTITY, "kind": "Service"}
    )
    receipt = await AddCandidateTool().endpoint(
        content=SUGGESTED_QUOTE, source="erasure-test", cluster_id=f"seals-{harness.namespace}",
        label=f"{CANARY_SUGGESTED} seal count", namespace=harness.namespace,
        structured={**subject, "rows": [{
            "attribute": "seals", "value_kind": "count", "value": SUGGESTED_VALUE,
            "at": "2025-07-03T00:00:00+00:00", "quote": SUGGESTED_QUOTE,
        }]},
    )
    match = re.search(r"Created CANDIDATE uuid=([0-9a-f-]{36})", receipt)
    assert match, receipt
    candidate = match.group(1)
    assert SUGGESTED_QUOTE in await MCP_READERS["list_candidates"](harness, ids)

    evidence = str(uuidlib.uuid5(TURN_ID_NAMESPACE, f"cand:{candidate}"))
    answer = await review_reply(harness, candidate)
    if form == "mention":
        state = await asyncio.to_thread(
            harness.ctx.built.graph_adapter.read_candidate_approval,
            uuid=candidate, namespace=harness.namespace,
        )
        assert state and state.get("approval_episode_uuid"), (answer, state)
        evidence = str(state["approval_episode_uuid"])
        await wait_ready(harness.ctx, evidence)
        answer = await review_reply(harness, candidate)
    assert "Approved candidate" in answer and ids.holder_uuid in answer, answer
    return Suggestion(candidate=candidate, evidence=evidence)
