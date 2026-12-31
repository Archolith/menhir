"""A question about a named past period never lets the current scalar View lead (#1945).

The current value is still shown, as advisory. Questions about the present that only mention a
past period keep their leading answer.
"""

from __future__ import annotations

import pytest

from menhir.domain.temporal_intent import (
    asks_about_past_period,
    classify_temporal_intent,
)
from tests.test_history_intent_current_advisory import _current

pytestmark = pytest.mark.unit

PAST = [
    "how many rare coins did I have last year",
    "how many rare coins did I have two years ago",
    "how many rare coins did I have in March",
    "how many rare coins did I have in 2024",
    "how many rare coins did I have back in 2024",
    "do I own more rare coins now than last year",
    "how has my rare coin count changed over time",
]
PRESENT = [
    "how many rare coins do I have",
    "how many rare coins now",
    "what was my rare coin count",
    "how many rare coins do I have that I bought last year",
    "how many rare coins do I have now, I had fewer last year",
    "what's the number of rare coins I own that I bought last year",
]


@pytest.mark.parametrize("query", [
    *PAST,
    "how many coins did I have in March 2024",
    "how many coins did I have at the end of 2024",
    "how many coins did I have in early March",
    "how many coins did I have a few months ago",
    "how much did I weigh yesterday",
    "how much did I weigh on Monday",
    "rare coins last year",
    "is my weight different from last month",
    "how has my address changed over the years",
    "how much has my weight changed since last year",
    "is my weight the same as last year",
    "how many coins did I have in Q3 2024",
    "do you remember how many coins I had last year",
    "can you tell me what my address was in 2020",
])
def test_past_period_questions(query):
    assert asks_about_past_period(query, current_year=2026)


@pytest.mark.parametrize("query", [
    *PRESENT,
    "how many coins did I buy in the last year",
    "how many coins did I buy in 2026",
    "how many years ago did I move",
    "how long ago did I move",
    "how many coins will I have in 2027",
    "what is my flight number in March",
    "did my last name change",
    "what's the price of the car I bought last year",
    "what\u2019s the address of the house I bought in 2020",
    "how many coins I've got that I bought last year",
    "what's my current phone number, which I changed in 2024",
    "what is my weight? It was 180 in 2020",
    "I moved last year. What's my address?",
    "how many coins will I own by March",
    "what's my balance by March",
    "my rent due on Friday",
    "",
])
def test_other_questions(query):
    assert not asks_about_past_period(query, current_year=2026)


def test_a_year_is_past_only_once_it_has_ended():
    query = "how many coins did I have in 2026"
    assert not asks_about_past_period(query, current_year=2026)
    assert asks_about_past_period(query, current_year=2027)


def test_the_history_lens_is_unchanged():
    """Only the lead decision changes: superseded facts are not pulled in for these questions."""
    assert not classify_temporal_intent(PAST[0]).include_invalidated


@pytest.mark.asyncio
@pytest.mark.parametrize("query", PAST)
async def test_current_view_is_advisory(stub_graphiti_client, stub_memory_graph_adapter, query):
    verdict, item = await _current(stub_graphiti_client, stub_memory_graph_adapter, query)
    assert verdict.status == "advisory"
    assert verdict.value == 37 and verdict.has_foundation is True
    assert item.is_scalar_authority is False


@pytest.mark.asyncio
@pytest.mark.parametrize("query", PRESENT)
async def test_current_view_still_leads(stub_graphiti_client, stub_memory_graph_adapter, query):
    verdict, item = await _current(stub_graphiti_client, stub_memory_graph_adapter, query)
    assert verdict.status == "leads"
    assert item.is_scalar_authority is True


@pytest.mark.asyncio
async def test_value_unchanged_since_before_the_period_is_advisory(
    stub_graphiti_client, stub_memory_graph_adapter,
):
    """Chosen behaviour: the fixture's value dates from 2026-07-02, before 'yesterday' and still
    current, yet it does not lead a question about yesterday."""
    verdict, _ = await _current(
        stub_graphiti_client, stub_memory_graph_adapter, "how many rare coins did I have yesterday")
    assert verdict.status == "advisory" and verdict.value == 37
