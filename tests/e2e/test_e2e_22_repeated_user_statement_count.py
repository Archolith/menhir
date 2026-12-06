"""E2E-22 - a repeated user statement is counted once per add_memory request (#1110).

``add_memory(text, user_statement=...)`` records the user's words as role='user'
:TurnEvidence (source_kind 'agent_quoted'). Before the fix the evidence was keyed on the text
alone, so three add_memory calls carrying the identical statement merged onto ONE node and the
counting lane saw one happening. The evidence is now keyed per request, so three calls give
three nodes and the counting lane folds them into a counted View of 3.

Drive: three ``add_memory`` calls (no idempotency key) in one stdio session, each with
``user_statement="The deploy failed again."``; recall before the pass (no counted total yet);
one ``POST /api/phase3/run``; recall again. The scripted model answers typed-scalar extraction
with nothing and counting extraction with one deploy-failure occurrence per listed turn.
"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest

from tests.e2e._harness.client import stdio_session
from tests.e2e._harness.config import E2EConfig
from tests.e2e._harness.evidence import LaneEvidence
from tests.e2e._harness.features import FeatureCombo
from tests.e2e._harness.phase3 import (
    COUNTING_PROMPT,
    SCALAR_PROMPT,
    Obs,
    authority_verdicts,
    close_pass,
    envelope_reply,
    lane_backend,
    run_phase3,
    scalar_views,
)
from tests.e2e._harness.scripted_provider import Rule, Script, scripted_model
from tests.e2e._harness.stack import graph_query

from menhir.domain.count_anchor_hint import COUNT_UNAVAILABLE_PREFIX

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(1500)]

COUNTING_ON = {
    "MENHIR_PERSONAL_MEMORY_SCALAR_STATE_ENABLED": "true",
    "MENHIR_PERSONAL_MEMORY_COUNTING_ENABLED": "true",
}

STATEMENT = "The deploy failed again."
ATTRIBUTE = "deploy_failure_count"
QUESTION = "How many times has the deploy failed?"
NO_TOTAL_NOTE = COUNT_UNAVAILABLE_PREFIX
REPEATS = 3

DEPLOY_FAILED = Obs("deploy failed", {
    "attribute": ATTRIBUTE, "value_kind": "count", "operation": "occurrence",
    "value": 1, "importance": "tracked"})

CRITERIA = [
    "each_add_memory_request_records_its_own_user_turn",
    "recall_before_the_pass_says_no_counted_total",
    "counted_view_totals_the_repeated_statements",
    "recall_after_the_pass_leads_with_the_counted_total",
    "no_unscripted_model_prompt",
]


def _text(result: object) -> str:
    content = getattr(result, "content", None) or []
    return "\n".join(getattr(item, "text", "") or "" for item in content)


def _recall_json(text: str) -> dict:
    try:
        parsed = json.loads(text)
    except ValueError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


async def test_e2e_22_repeated_user_statement_count(
    e2e_config: E2EConfig, e2e_installed, fresh_graph, feature_combo: FeatureCombo,
    feature_env: dict[str, str], lane_evidence: LaneEvidence,
) -> None:
    namespace = f"e2e22-{uuid4().hex[:12]}"
    # The scalar rule answers with no observations (empty envelopes); the counting rule yields
    # one deploy-failure occurrence for every listed turn that says the deploy failed.
    script = Script([
        Rule("scalar", SCALAR_PROMPT, envelope_reply([])),
        Rule("counting", COUNTING_PROMPT, envelope_reply([DEPLOY_FAILED])),
    ])
    with scripted_model(script) as model:
        env = {**feature_env, **model.env, **COUNTING_ON}
        with lane_backend(e2e_config, e2e_installed, lane_evidence, env):
            async with stdio_session(e2e_config, e2e_installed.venv_python, lane_evidence,
                                     feature_env=env) as client:
                for number in range(REPEATS):
                    # The memory text must not contain the scripted phrase "deploy failed", so
                    # only the quoted user turn (not the episode) can yield an occurrence.
                    reply = _text(await client.call_tool("add_memory", {
                        "text": f"The user reported a broken release, report {number + 1}.",
                        "namespace": namespace, "user_statement": STATEMENT}))
                    assert "episode_id" in reply, reply[:400]

                turns = graph_query(
                    e2e_config,
                    "MATCH (t:TurnEvidence) WHERE t.namespace = $ns AND t.role = 'user' "
                    "AND t.text = $text "
                    "RETURN t.turn_id AS turn_id, t.source_kind AS source_kind",
                    ns=namespace, text=STATEMENT,
                )
                lane_evidence.attach("turn-evidence.json", json.dumps(turns, indent=2, default=str))
                lane_evidence.record(
                    "each_add_memory_request_records_its_own_user_turn",
                    passed=len(turns) == REPEATS
                    and len({t["turn_id"] for t in turns}) == REPEATS
                    and all(t["source_kind"] == "agent_quoted" for t in turns),
                    detail={"expected": REPEATS, "found": len(turns), "turns": turns,
                            "regression": "one merged node means the statement was keyed on "
                                          "its text, not on the request (#1110)"},
                )

                before_text = _text(await client.call_tool(
                    "recall_memories", {"query": QUESTION, "namespace": namespace}))
                lane_evidence.attach("recall-before.json", before_text)
                before = _recall_json(before_text)
                before_counted = [v for v in authority_verdicts(before_text)
                                  if v.get("attribute") == ATTRIBUTE]
                before_hint = str(before.get("query_hint") or "")
                # The note comes from count_unavailable_hint in recall_pipeline (a parallel change).
                lane_evidence.record(
                    "recall_before_the_pass_says_no_counted_total",
                    passed=NO_TOTAL_NOTE in before_hint and not before_counted,
                    detail={"query_hint": before_hint, "counted_verdicts": before_counted},
                )

                result = run_phase3(e2e_config, lane_evidence, namespace)
                views = [v for v in scalar_views(e2e_config, namespace)
                         if v["attribute"] == ATTRIBUTE]
                lane_evidence.attach("views.json", json.dumps(views, indent=2, default=str))
                lane_evidence.record(
                    "counted_view_totals_the_repeated_statements",
                    passed=len(views) == 1 and float(views[0]["value"]) == float(REPEATS)
                    and views[0]["basis"] == "counted",
                    detail={"views": views,
                            "counting_occurrences_stored": result.get("counting_occurrences_stored")},
                )

                after_text = _text(await client.call_tool(
                    "recall_memories", {"query": QUESTION, "namespace": namespace}))
                lane_evidence.attach("recall-after.json", after_text)
                after = _recall_json(after_text)
                lead = [v for v in authority_verdicts(after_text)
                        if v.get("attribute") == ATTRIBUTE]
                after_hint = str(after.get("query_hint") or "")
                lane_evidence.record(
                    "recall_after_the_pass_leads_with_the_counted_total",
                    passed=len(lead) == 1 and str(lead[0].get("value")) in {"3", "3.0"}
                    and lead[0].get("basis") == "counted"
                    and NO_TOTAL_NOTE not in after_hint,
                    detail={"verdicts": authority_verdicts(after_text), "query_hint": after_hint},
                )
    lane_evidence.attach("model-calls.json", script.evidence())
    lane_evidence.record("no_unscripted_model_prompt", passed=not script.unmatched,
                         detail=script.unmatched[:5])
    close_pass(lane_evidence, CRITERIA)
