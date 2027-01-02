"""Past-period phrases that #1948 missed, and a past remark placed before a question about now."""

from __future__ import annotations

import pytest

from menhir.domain.temporal_intent import asks_about_past_period
from tests.test_history_intent_current_advisory import _current

pytestmark = pytest.mark.unit

NEW_PERIODS = [
    "how many rare coins did I have last Christmas",
    "how many rare coins did I have the other day",
    "how many rare coins did I have in '23",
    "how many rare coins did I have in ’23",
    "how many rare coins did I have in ‘23",
    "how many rare coins did I have in March '23",
    "how much did I weigh last Thanksgiving",
    "how much did I weigh on my last birthday",
    "how much did I weigh in '98",
    "how many rare coins did I have in '38",
    *[f"how many rare coins did I have last {day}" for day in (
        "xmas", "Easter", "Halloween", "Hanukkah", "Passover", "Ramadan", "Eid", "Diwali", "New Year",
        "New Year's", "Valentine's Day", "Fourth of July", "4th of July", "Labor Day", "Mother's Day",
        "Yom Kippur")],
    *[f"how many rare coins did I have the other {span}" for span in ("night", "week", "weekend", "month")],
]

REMARK_FIRST = [
    "Last year I had 10 coins, how many rare coins do I have?",
    "Last year, I had 10 rare coins. How many do I have?",
    "I had 10 rare coins last Christmas, how many do I have?",
    "In 2023 I had 10 rare coins; how many do I have?",
    "In '23 I had 10 rare coins - how many do I have?",
    "My rent was 900 last year. What's my rent?",
    "Two years ago I had 10 rare coins. Can you tell me how many I have?",
    "On my last birthday I had 10 rare coins. How many do I have?",
    "During last Christmas, I had 10 rare coins. How many rare coins do we own?",
    "I lived in Ohio last year. Where do I live?",
    "My rent was 900 last year. Tell me my rent.",
]

STILL_PAST = [
    "Last year I had 10 coins, how many did I have in March?",
    "Last year I had 10 coins, how many do I have compared to then?",
    "Last year I had 10 coins, how many more do I have?",
    "Last year I had 10 coins, wasn't it?",
    "Last year I had 10 coins, right?",
    "Last year I had how many coins?",
    "I had 10 coins in March. How many do I have? Last year?",
    "I had 10 coins in March. How many do I have? And last year?",
    "I had a flat last year, what is the address?",
    "I had a flat last year, what is my address there?",
    "I had 10 coins last year, how many of those do I have?",
    "I had 10 coins last year, how many do I need to get back to that?",
    "I had 10 coins last year, what is my count and what was it in March?",
    "I had 10 coins last year? How many do I have?",
    *[f"Last year I had 10 coins, {question}?" for question in (
        "how many have I lost", "how many have I sold", "how many extra do I have", "how many can I sell",
        "how many will I have", "how many should I have",
        "how many do I have in March", "how many do I have on Friday", "how many do I have at Christmas",
        "how many do I have on 2023-01-01", "how many do I have at the end of the year",
        "how many do I have over the years", "how many do I have each month", "how many do I have per year",
        "how many do I have in comparison", "how many do I have in contrast", "how many of it do I have",
        "how many do I have when I started", "how many do I have? What is my rent",
        "what is my highest count", "what is my initial count", "what are all my counts",
        "what is my count at year end", "what is my count this year", "what is my count on 1 January",
    )],
    *[f"My rent was 900 last year. {question}?" for question in (
        "How much has my rent risen", "What is my rent growth", "What's my rent hike", "What is my rent trend",
    )],
]

NOT_PAST = [
    "how many coins do I have that I bought last Christmas",
    "how many coins do I have that I bought the other day",
    "how many coins do I have that I bought in '23",
    "how many coins will I have in '28",
    "my budget in '30",
    "how many coins did I buy in '27",
    "how many coins did I buy since the last Christmas",
    "how many coins did I have in '37",
    "how many coins did I buy in '10s",
    "how many coins did I sell in '10 minutes'",
]


@pytest.mark.parametrize("query", [*NEW_PERIODS, *STILL_PAST])
def test_questions_about_a_past_period(query):
    assert asks_about_past_period(query, current_year=2027)


@pytest.mark.parametrize("query", [*REMARK_FIRST, *NOT_PAST])
def test_questions_that_are_not_about_a_past_period(query):
    assert not asks_about_past_period(query, current_year=2027)


@pytest.mark.asyncio
@pytest.mark.parametrize(("query", "status"), [
    *[(query, "advisory") for query in NEW_PERIODS[:3]],
    (REMARK_FIRST[0], "leads"),
    (STILL_PAST[0], "advisory"),
])
async def test_recall_leads_only_for_questions_about_now(
    stub_graphiti_client, stub_memory_graph_adapter, query, status,
):
    verdict, item = await _current(stub_graphiti_client, stub_memory_graph_adapter, query)
    assert verdict.status == status
    assert item.is_scalar_authority is (status == "leads")
