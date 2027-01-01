"""A question that asks for the value now stays about now when the past is only a side remark (S3.6.1 F14).

"What is my current rare coin count? I counted earlier" used to be read as a question about a
previous value, so today's count was shown only as background.
"""

from __future__ import annotations

import pytest

from menhir.domain.scalar_view_authority import QueryIntent, authority_query_intent
from menhir.domain.temporal import TemporalQuery
from menhir.domain.temporal_intent import classify_temporal_intent
from tests.test_history_intent_current_advisory import _current

pytestmark = pytest.mark.unit

NOW = [
    "What is my current rare coin count? I counted earlier",
    "How many rare coins do I own now, before I buy more?",
    "how many rare coins do I own now before I buy more",
    "Before I buy more, how many rare coins do I own now?",
    "Earlier I had 20, how many rare coins do I have now?",
    "My rent used to be 900. What is it now?",
    "It used to be 900 - what's my rent today?",
    "Can you tell me my current rent? I previously paid 900.",
    "We previously used Postgres; which database do we currently use?",
    "What’s my current rent? It’s no longer 900.",
]

PAST = [
    "What is my current rent compared to before?",
    "What was my rent before the current lease?",
    "How many coins did I have before now?",
    "What is my current rent, and before?",
    "What is my current rent and what was it before?",
    "What is my current rent? What was it before?",
    "What is my current rent? And what about earlier?",
    "What is my current rent? I also want to know what it was before.",
    "What is my current rent? I need the earlier one too.",
    "Is my current address still the one from before I moved?",
    "What is my current address, and before I moved?",
    "What is the history of my current rent?",
    "What is my current job and my former job?",
    "Do I have more coins now? I counted 20 earlier.",
    "Has my rent changed now? I paid 900 before.",
    "What did my rent used to be? I now live in Boston.",
    "I counted earlier and now I forget",
    "how many rare coins did I have before",
]


@pytest.mark.parametrize("query", NOW)
def test_a_question_about_now_with_a_past_aside_is_about_now(query):
    intent = classify_temporal_intent(query)
    assert intent.query is TemporalQuery.CURRENT_BELIEF
    assert intent.cue is not None and not intent.include_invalidated
    assert authority_query_intent(query) is QueryIntent.CURRENT_STATE


@pytest.mark.parametrize("query", PAST)
def test_a_question_that_asks_about_the_past_stays_about_the_past(query):
    assert classify_temporal_intent(query).query is TemporalQuery.AS_KNOWN_AT
    assert authority_query_intent(query) is QueryIntent.PREVIOUS_VALUE


def test_a_date_still_wins_over_a_current_word():
    query = "What is my current rent? I paid 900 earlier, as of 2026-01-08."
    assert classify_temporal_intent(query).query is TemporalQuery.AS_OF_WORLD


@pytest.mark.asyncio
@pytest.mark.parametrize(("query", "status"), [
    (NOW[0], "leads"),
    (NOW[1], "leads"),
    ("What is my current rare coin count compared to before?", "advisory"),
])
async def test_recall_leads_with_the_current_value_only_when_asked_for_it(
    stub_graphiti_client, stub_memory_graph_adapter, query, status,
):
    verdict, item = await _current(stub_graphiti_client, stub_memory_graph_adapter, query)
    assert verdict.status == status
    assert item.is_scalar_authority is (status == "leads")
