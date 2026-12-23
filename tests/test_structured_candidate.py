"""Unit tests for ``menhir.domain.structured_candidate`` (pure: no graph, no I/O).

Every rule has a test that fails if it is removed: each subject form, both/neither subject,
unknown kind, an unparseable relation, 0 and 21 rows, each invalid row field, duplicate rows,
unknown keys, scrub applied to user text, and canonical JSON stable across key order.
"""

from __future__ import annotations

import json

import pytest

from menhir.domain.structured_candidate import (
    MAX_ATTRIBUTE_LEN,
    MAX_ENTITY_UUID_LEN,
    MAX_MENTION_LEN,
    MAX_QUOTE_LEN,
    coerce_structured_candidate,
    parse_structured_candidate,
)

pytestmark = pytest.mark.unit

AWS = "AKIAIOSFODNN7EXAMPLE"


def _row(**overrides):
    row = {
        "attribute": "age",
        "value_kind": "count",
        "value": 40,
        "quote": "he is 40",
    }
    row.update(overrides)
    return row


def _payload(**overrides):
    payload = {"entity_uuid": "ent-1", "rows": [_row()]}
    payload.update(overrides)
    return payload


# --------------------------------------------------------------------------- subject forms
def test_entity_uuid_subject_parses() -> None:
    got = parse_structured_candidate(_payload())
    assert got.entity_uuid == "ent-1"
    assert got.mention is None and got.kind is None and got.relation is None


def test_mention_kind_subject_parses_without_relation() -> None:
    got = parse_structured_candidate({"mention": "my brother", "kind": "Person", "rows": [_row()]})
    assert got.entity_uuid is None
    assert got.mention == "my brother"
    assert got.kind == "Person"
    assert got.relation is None


def test_mention_subject_with_relation_stores_canonical_role() -> None:
    got = parse_structured_candidate(
        {"mention": "my sister", "kind": "Person", "relation": "sister", "rows": [_row()]}
    )
    assert got.relation == "sister"


def test_relation_is_normalized_to_canonical_role() -> None:
    # "mom" is a synonym of "mother"; the canonical role is stored.
    got = parse_structured_candidate(
        {"mention": "my mom", "kind": "Person", "relation": "mom", "rows": [_row()]}
    )
    assert got.relation == "mother"


def test_both_subjects_is_rejected() -> None:
    with pytest.raises(ValueError, match="not both"):
        parse_structured_candidate(
            {"entity_uuid": "ent-1", "mention": "my brother", "kind": "Person", "rows": [_row()]}
        )


def test_neither_subject_is_rejected() -> None:
    with pytest.raises(ValueError, match="requires a subject"):
        parse_structured_candidate({"rows": [_row()]})


def test_entity_uuid_blank_is_rejected() -> None:
    with pytest.raises(ValueError, match="entity_uuid"):
        parse_structured_candidate(_payload(entity_uuid="   "))


def test_entity_uuid_too_long_is_rejected() -> None:
    with pytest.raises(ValueError, match=f"at most {MAX_ENTITY_UUID_LEN}"):
        parse_structured_candidate(_payload(entity_uuid="x" * (MAX_ENTITY_UUID_LEN + 1)))


def test_mention_too_long_is_rejected() -> None:
    with pytest.raises(ValueError, match=f"at most {MAX_MENTION_LEN}"):
        parse_structured_candidate(
            {"mention": "m" * (MAX_MENTION_LEN + 1), "kind": "Person", "rows": [_row()]}
        )


def test_unknown_kind_is_rejected() -> None:
    with pytest.raises(ValueError, match="kind must be one of"):
        parse_structured_candidate({"mention": "my brother", "kind": "Alien", "rows": [_row()]})


def test_missing_kind_on_mention_is_rejected() -> None:
    with pytest.raises(ValueError, match="requires a kind"):
        parse_structured_candidate({"mention": "my brother", "rows": [_row()]})


def test_unparseable_relation_is_rejected() -> None:
    with pytest.raises(ValueError, match="not a recognized relation"):
        parse_structured_candidate(
            {"mention": "my brother", "kind": "Person", "relation": "arch-nemesis", "rows": [_row()]}
        )


def test_kind_or_relation_with_entity_uuid_is_rejected() -> None:
    with pytest.raises(ValueError, match="apply only to a mention subject"):
        parse_structured_candidate(_payload(kind="Person"))


# --------------------------------------------------------------------------- rows
def test_zero_rows_is_rejected() -> None:
    with pytest.raises(ValueError, match="between 1 and 20"):
        parse_structured_candidate(_payload(rows=[]))


def test_twenty_one_rows_is_rejected() -> None:
    with pytest.raises(ValueError, match="between 1 and 20"):
        parse_structured_candidate(_payload(rows=[_row(attribute=f"attr-{i}") for i in range(21)]))


def test_twenty_rows_is_accepted() -> None:
    got = parse_structured_candidate(_payload(rows=[_row(attribute=f"attr-{i}") for i in range(20)]))
    assert len(got.rows) == 20


def test_row_requires_attribute() -> None:
    with pytest.raises(ValueError, match="requires an attribute"):
        parse_structured_candidate(_payload(rows=[{"value_kind": "count", "value": 1, "quote": "q"}]))


def test_row_attribute_too_long_is_rejected() -> None:
    with pytest.raises(ValueError, match=f"at most {MAX_ATTRIBUTE_LEN}"):
        parse_structured_candidate(_payload(rows=[_row(attribute="a" * (MAX_ATTRIBUTE_LEN + 1))]))


def test_row_value_kind_invalid_is_rejected() -> None:
    with pytest.raises(ValueError, match="value_kind must be one of"):
        parse_structured_candidate(_payload(rows=[_row(value_kind="nonsense")]))


def test_row_operation_invalid_is_rejected() -> None:
    with pytest.raises(ValueError, match="operation must be one of"):
        parse_structured_candidate(_payload(rows=[_row(operation="teleport")]))


def test_row_scope_must_be_a_string() -> None:
    with pytest.raises(ValueError, match="scope must be a string"):
        parse_structured_candidate(_payload(rows=[_row(scope=5)]))


def test_row_unit_must_be_a_string() -> None:
    with pytest.raises(ValueError, match="unit must be a string"):
        parse_structured_candidate(_payload(rows=[_row(unit=7)]))


def test_row_requires_value() -> None:
    with pytest.raises(ValueError, match="requires a value"):
        parse_structured_candidate(
            _payload(rows=[{"attribute": "age", "value_kind": "count", "quote": "q"}])
        )


def test_row_value_must_be_scalar() -> None:
    with pytest.raises(ValueError, match="JSON scalar"):
        parse_structured_candidate(_payload(rows=[_row(value={"not": "scalar"})]))


def test_row_value_validated_by_typed_assertion_rules() -> None:
    # A count value must be an integer; a fractional count is refused by the shared validator.
    with pytest.raises(ValueError, match="count"):
        parse_structured_candidate(_payload(rows=[_row(value_kind="count", value=4.5)]))


def test_row_requires_quote() -> None:
    with pytest.raises(ValueError, match="requires a quote"):
        parse_structured_candidate(
            _payload(rows=[{"attribute": "age", "value_kind": "count", "value": 1}])
        )


def test_row_quote_too_long_is_rejected() -> None:
    with pytest.raises(ValueError, match=f"at most {MAX_QUOTE_LEN}"):
        parse_structured_candidate(_payload(rows=[_row(quote="q" * (MAX_QUOTE_LEN + 1))]))


def test_row_at_must_be_iso() -> None:
    with pytest.raises(ValueError, match="ISO-8601"):
        parse_structured_candidate(_payload(rows=[_row(at="last tuesday")]))


def test_row_at_accepts_iso_date_and_datetime() -> None:
    got = parse_structured_candidate(_payload(rows=[_row(at="2026-01-02")]))
    assert got.rows[0].at == "2026-01-02T00:00:00+00:00"
    got = parse_structured_candidate(_payload(rows=[_row(at="2026-01-02T03:04:05+00:00")]))
    assert got.rows[0].at == "2026-01-02T03:04:05+00:00"


def test_row_defaults_operation_and_scope() -> None:
    got = parse_structured_candidate(_payload(rows=[_row()]))
    assert got.rows[0].operation == "absolute"
    assert got.rows[0].scope == ""
    assert got.rows[0].unit == ""


def test_duplicate_rows_are_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate row"):
        parse_structured_candidate(_payload(rows=[_row(), _row(quote="he is still 40")]))


def test_duplicate_ignores_differing_quote_and_at() -> None:
    # Same attribute/scope/value_kind/unit/operation/normalized value -> duplicate.
    with pytest.raises(ValueError, match="duplicate row"):
        parse_structured_candidate(
            _payload(rows=[_row(), _row(quote="different words", at="2026-01-01")])
        )


def test_distinct_rows_are_allowed() -> None:
    got = parse_structured_candidate(
        _payload(rows=[_row(attribute="age"), _row(attribute="height", value=180.0, value_kind="measurement")])
    )
    assert len(got.rows) == 2


# --------------------------------------------------------------------------- top-level keys
def test_unknown_top_level_key_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown key"):
        parse_structured_candidate(_payload(bogus=1))


def test_unknown_row_key_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown key"):
        parse_structured_candidate(_payload(rows=[_row(extra=True)]))


# --------------------------------------------------------------------------- scrub
def test_mention_and_quote_are_scrubbed() -> None:
    got = parse_structured_candidate(
        {
            "mention": f"my brother {AWS}",
            "kind": "Person",
            "rows": [_row(quote=f"key {AWS} said so")],
        }
    )
    assert AWS not in got.mention
    assert AWS not in got.rows[0].quote
    assert "[REDACTED:" in got.mention
    assert "[REDACTED:" in got.rows[0].quote


# --------------------------------------------------------------------------- canonical JSON
def test_canonical_json_is_stable_across_key_order() -> None:
    a = parse_structured_candidate(
        {
            "mention": "my brother",
            "kind": "Person",
            "relation": "brother",
            "rows": [{"quote": "q", "value": 40, "value_kind": "count", "attribute": "age"}],
        }
    )
    b = parse_structured_candidate(
        {
            "rows": [{"attribute": "age", "value_kind": "count", "value": 40, "quote": "q"}],
            "relation": "brother",
            "kind": "Person",
            "mention": "my brother",
        }
    )
    assert a.to_json() == b.to_json()
    payload = json.loads(a.to_json())
    assert list(payload.keys()) == sorted(payload.keys())


def test_canonical_json_round_trips_through_json() -> None:
    got = parse_structured_candidate(_payload())
    again = parse_structured_candidate(json.loads(got.to_json()))
    assert again.to_json() == got.to_json()


# --------------------------------------------------------------------------- coerce
def test_coerce_none_is_none() -> None:
    assert coerce_structured_candidate(None) is None


def test_coerce_accepts_parsed_object() -> None:
    parsed = parse_structured_candidate(_payload())
    assert coerce_structured_candidate(parsed) is parsed


def test_coerce_accepts_json_string_and_mapping() -> None:
    parsed = parse_structured_candidate(_payload())
    assert coerce_structured_candidate(parsed.to_json()) == parsed
    assert coerce_structured_candidate(_payload()) == parsed


def test_coerce_rejects_other_types() -> None:
    with pytest.raises(ValueError, match="structured must be"):
        coerce_structured_candidate(123)


def test_mention_kind_is_matched_case_insensitively_and_normalized() -> None:
    # B11: "person" is accepted and stored as the canonical label "Person".
    got = parse_structured_candidate({"mention": "my brother", "kind": " person ", "rows": [_row()]})
    assert got.kind == "Person"


@pytest.mark.parametrize("at", ["2026-01-02T03:04:05Z", "2026-01-02T05:04:05+02:00",
                                "2026-01-02T03:04:05Z[UTC]", "2026-01-02 03:04:05"])
def test_row_at_is_stored_as_one_utc_spelling(at: str) -> None:
    got = parse_structured_candidate(_payload(rows=[_row(at=at)]))
    assert got.rows[0].at == "2026-01-02T03:04:05+00:00"


def test_an_unreadable_stored_payload_reads_as_none() -> None:
    """Fails if one damaged candidate row fails the whole candidate list."""
    from menhir.infrastructure.candidate_repository import _with_structured

    row = _with_structured({"uuid": "c1", "structured_json": "{not json"})
    assert row["structured"] is None
    assert row["approval_state"] is None
