"""Tests for temporal-intent detection (Chronostratum Rung 2)."""

from __future__ import annotations

import pytest

from menhir.domain.temporal import InvalidTemporalCutoff, RecallTemporalContext, TemporalQuery
from menhir.domain.temporal_intent import capture_recall_temporal, classify_temporal_intent


def test_default_is_current_belief() -> None:
    i = classify_temporal_intent("where does the card mapping live")
    assert i.query is TemporalQuery.CURRENT_BELIEF
    assert i.include_invalidated is False


def test_explicit_current_cue() -> None:
    i = classify_temporal_intent("what is the recall floor currently")
    assert i.query is TemporalQuery.CURRENT_BELIEF
    assert i.cue == "currently"


def test_history_cue_includes_invalidated() -> None:
    i = classify_temporal_intent("what did we believe before the load-order fix")
    assert i.query is TemporalQuery.AS_KNOWN_AT
    assert i.include_invalidated is True
    assert i.cue in ("what did we believe", "before")


def test_regression_cue() -> None:
    i = classify_temporal_intent("did the partition logic regress")
    assert i.query is TemporalQuery.AS_KNOWN_AT
    assert i.include_invalidated is True


def test_as_of_date_is_world_time() -> None:
    i = classify_temporal_intent("what was true as of 2026-01-08")
    assert i.query is TemporalQuery.AS_OF_WORLD
    assert i.as_of == "2026-01-08"
    assert i.include_invalidated is True


def test_explicit_belief_cue_uses_knowledge_cutoff() -> None:
    i = classify_temporal_intent("what did we believe as of 2026-01-07")
    assert i.query is TemporalQuery.AS_KNOWN_AT
    assert i.as_of == "2026-01-07"


def test_ocean_currents_are_not_a_current_state_cue() -> None:
    assert classify_temporal_intent("How do ocean currents work?").cue is None


@pytest.mark.parametrize("text", [
    "notes on 2026-2027 school calendar",
    "notes at 2026-yearbook",
    "notes on 2026-03-20-release",
])
def test_hyphenated_names_are_not_cutoffs(text: str) -> None:
    assert classify_temporal_intent(text).as_of is None
    assert capture_recall_temporal(text).cutoff is None


@pytest.mark.parametrize("cutoff", ["2026-13-40", "2026-03-20T25:61", "2026-03-20T"])
def test_malformed_date_in_query_text_means_no_cutoff(cutoff: str) -> None:
    text = f"what was true on {cutoff}?"
    assert classify_temporal_intent(text).as_of == cutoff
    temporal = capture_recall_temporal(text)
    assert temporal.cutoff is None and temporal.cutoff_text is None
    # An explicit caller cutoff stays strict.
    with pytest.raises(InvalidTemporalCutoff):
        RecallTemporalContext.capture(cutoff)


def test_datetime_cutoff_keeps_explicit_offset_and_trims_sentence_period() -> None:
    temporal = capture_recall_temporal("what was true at 2026-03-20T12:30:00-05:00.")
    assert temporal.cutoff_text == "2026-03-20T12:30:00-05:00"
    assert temporal.cutoff is not None
    assert temporal.cutoff.isoformat() == temporal.cutoff_text
