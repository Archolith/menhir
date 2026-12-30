"""Boolean negation: "not", "no" and "never" are read as the stated "no" (#1505, #1506).

Each row is scripted, so these pin the source checks themselves rather than any model's behaviour.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from menhir.services.typed_scalar_rules import parse_scalar_row

UNITS = {"duration": "minutes", "frequency": "per_week"}

#: The one row with a third-party subject.
SUBJECTS = {"She has never smoked.": "Alice"}


def _parse(kind, source, value, *, attribute="probe", span=None, unit=None, operation="absolute",
           subject="user"):
    episode = SimpleNamespace(uuid="ep", content=source, reference_time="2026-07-01T10:00:00+00:00")
    row = {
        "subject": subject, "attribute": attribute, "scope": "", "value_kind": kind,
        "unit": UNITS.get(kind, "") if unit is None else unit, "display": "", "when": "",
        "operation": operation, "value": value, "stated_span": span or source, "episode": 0,
    }
    drops: list[str] = []
    return parse_scalar_row(row, [episode], drops.append), drops


def _assert_value(sentence: str, attribute: str, value: bool, expected: str, subject: str) -> None:
    proposal, drops = _parse("boolean", sentence, value, attribute=attribute, subject=subject)
    if expected == "admitted":
        assert proposal is not None
        assert drops == []
        assert proposal.value is value
    else:
        assert proposal is None
        assert drops == [expected]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("sentence", "attribute", "true_result", "false_result"),
    [
        ("I have not finished the course.", "finished_course", "negated_value", "admitted"),
        ("I have no passport.", "has_passport", "negated_value", "admitted"),
        ("She has never smoked.", "smokes", "negated_value", "admitted"),
        ("I have still not finished the course.", "finished_course", "negated_value", "admitted"),
        ("I haven't finished the course.", "finished_course", "negated_value", "admitted"),
        ("I've not finished the course.", "finished_course", "negated_value", "admitted"),
        ("I have a passport.", "has_passport", "admitted", "boolean_source_mismatch"),
        ("I have never smoked.", "never_smoked", "admitted", "boolean_source_mismatch"),
        ("I have not only finished the course but passed it.", "finished_course",
         "negated_value", "boolean_source_mismatch"),
        ("I have no doubt I finished the course.", "finished_course",
         "negated_value", "boolean_source_mismatch"),
        ("I have no dog but I have cats.", "has_cats", "admitted", "boolean_source_mismatch"),
        # Known limit: this correct False is dropped, as before.
        ("I have no dog but I have cats.", "has_dog", "negated_value", "boolean_source_mismatch"),
        # Known limit: this correct False is dropped, as before.
        ("I have cats but no allergy.", "cat_allergy", "negated_value", "boolean_source_mismatch"),
        # Known limit: this correct False is dropped, because the next row must be.
        ("I own cats but have no allergy.", "cat_allergy", "negated_value", "negated_value"),
        ("I own cats but have no dog allergy.", "cat_allergy", "negated_value", "negated_value"),
        ("I have cats but haven't got an allergy.", "cat_allergy", "negated_value",
         "boolean_source_mismatch"),
        ("I have cats but maybe an allergy.", "cat_allergy", "hedged_value",
         "boolean_source_mismatch"),
        ("I have an allergy to cats.", "cat_allergy", "admitted", "boolean_source_mismatch"),
        ("I completed the course that was offered in Java.", "completed_java_course",
         "admitted", "negated_value"),
        # Known limit: the correct True is dropped, because only the first "allergy" is read.
        ("I have no dog allergy, but I have a cat allergy.", "cat_allergy",
         "negated_value", "boolean_source_mismatch"),
        ("I have cats but I'm not allergic.", "cat_allergy", "negated_value", "boolean_source_mismatch"),
        ("I have cats and don\u2019t have an allergy.", "cat_allergy", "negated_value",
         "boolean_source_mismatch"),
        # The negated "have" is about something else, so it is no reason to store a False.
        ("I have no allergies and I am vegetarian.", "is_vegetarian", "negated_value",
         "boolean_source_mismatch"),
        ("I have no cat and a dog.", "has_dog", "negated_value", "boolean_source_mismatch"),
        ("I have no idea why I smoke.", "smokes", "negated_value", "boolean_source_mismatch"),
        ("I have never not had a dog.", "has_dog", "negated_value", "boolean_source_mismatch"),
        ("I have not just a dog but a horse.", "has_dog", "negated_value", "boolean_source_mismatch"),
        ("I have never missed a run.", "runs", "negated_value", "boolean_source_mismatch"),
        ("I have no car insurance.", "has_car", "negated_value", "boolean_source_mismatch"),
        ("I have no car insurance.", "car_insurance", "negated_value", "admitted"),
        ("I have no cats because of my allergy.", "cat_allergy", "negated_value",
         "boolean_source_mismatch"),
        ("I have no car insurance, but I have a car.", "has_car", "negated_value",
         "boolean_source_mismatch"),
        # A negation or hedge that is not about the later word leaves the True alone.
        ("I volunteer at a no-kill shelter.", "volunteer_shelter", "admitted", "negated_value"),
        ("I speak not only French but Spanish.", "speaks_french", "admitted", "negated_value"),
        ("I completed without any help the Java course.", "completed_java_course", "admitted",
         "negated_value"),
        ("I cook for whoever could use a warm dinner.", "cooks_dinner", "admitted", "negated_value"),
    ],
)
def test_boolean_negation_keeps_the_stated_polarity(sentence, attribute, true_result, false_result):
    subject = SUBJECTS.get(sentence, "user")
    _assert_value(sentence, attribute, True, true_result, subject)
    _assert_value(sentence, attribute, False, false_result, subject)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("sentence", "attribute"),
    [
        ("I have no passport yet.", "has_passport"),
        ("I have no car right now.", "has_car"),
        ("I like trains. I have no car. I walk to work.", "has_car"),
        ("I have never been married.", "is_married"),
        ("I have no dog allergy!", "dog_allergy"),
    ],
)
def test_a_sentence_that_is_only_the_denial_keeps_its_no(sentence, attribute):
    _assert_value(sentence, attribute, False, "admitted", "user")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("sentence", "attribute", "quote"),
    [
        # Words after the attribute change what is denied.
        ("I have not been married long.", "is_married", None),
        ("I have not visited Japan since 2010.", "visited_japan", None),
        ("I have never smoked indoors.", "smokes", None),
        ("I have no siblings but one sister.", "has_siblings", None),
        ("I have no allergies to cats.", "has_allergies", None),
        ("I have no allergies, except to penicillin.", "has_allergies", None),
        ("I have no passport, I think.", "has_passport", None),
        ("I have no pets; just a goldfish.", "has_pets", None),
        ("I have no dog's bed.", "has_dog", None),
        ("I have no car/bike insurance.", "has_car", None),
        ("I have no dog-walker.", "has_dog", None),
        ("I have no car... well, I've got my mum's old one.", "has_car", None),
        ("I have not completed the Java course.", "completed_course", None),
        ("I have no car?", "has_car", None),
        # The quote leaves out the part that changes it.
        ("I have no pets except a cat.", "has_pets", "I have no pets"),
        ("I have no car insurance.", "has_car", "I have no car"),
        ("It is not true that I have no car.", "has_car", "I have no car"),
        ("She thinks I have no car.", "has_car", "I have no car"),
        ("If I have no car, I take the bus.", "has_car", "I have no car"),
    ],
)
def test_a_negated_have_that_says_more_is_no_reason_to_store_a_no(sentence, attribute, quote):
    proposal, drops = _parse("boolean", sentence, False, attribute=attribute, span=quote)
    assert proposal is None
    assert drops in (["boolean_source_mismatch"], ["hedged_value"])
