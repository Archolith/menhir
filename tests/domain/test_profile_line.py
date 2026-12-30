"""``render_profile_line``: the pure one-line renderer for a compact entity profile.

Counterexamples first: each rule (kind/aliases, relation wording, change wording,
facts, markers, caps, whitespace) is named by the test that fails if the rule is
removed. The renderer is pure, so every case is a plain dict in / string out.
"""

from __future__ import annotations

import pytest

from menhir.domain.profile_line import (
    PROVEN_CHANGE_KINDS,
    render_profile_line,
)

pytestmark = pytest.mark.unit


def _profile(**over) -> dict:
    base: dict = {
        "uuid": "ent-1",
        "name": "Sam",
        "kind": "person",
        "names": [],
        "relations": [],
        "state": [],
        "facts": [],
        "disputed": False,
        "state_incomplete": False,
    }
    base.update(over)
    return base


def _relation(label, *, to_self, holder_is_self_entity, other="Lily", kind=None) -> dict:
    return {
        "kind": kind,
        "label": label,
        "other_name": other,
        "to_self": to_self,
        "holder_is_self_entity": holder_is_self_entity,
    }


def _state(attribute, value, *, change_kind=None, previous_value=None) -> dict:
    return {
        "attribute": attribute,
        "value": value,
        "change_kind": change_kind,
        "changed_at": None,
        "previous_value": previous_value,
    }


# --------------------------------------------------------------- identity / aliases


def test_name_and_kind_in_parenthesis() -> None:
    assert render_profile_line(_profile()) == "[Profile] Sam (person)"


def test_kind_omitted_when_absent() -> None:
    assert render_profile_line(_profile(kind=None)) == "[Profile] Sam"


def test_up_to_three_also_names() -> None:
    line = render_profile_line(_profile(names=["Sammy", "S", "Sammy-boy", "fourth"]))
    assert line == '[Profile] Sam (person; also "Sammy", "S", "Sammy-boy")'
    assert "fourth" not in line


def test_blank_alias_is_skipped() -> None:
    assert '"' in render_profile_line(_profile(names=["  ", "Sammy"]))


def test_no_alias_leaves_no_also() -> None:
    assert "also" not in render_profile_line(_profile(names=[]))


# --------------------------------------------------------------- relations


def test_other_kind_is_label_and_other() -> None:
    line = render_profile_line(_profile(relations=[
        _relation("other:WORKS_ON", to_self=False, holder_is_self_entity=False,
                  other="Acme", kind="other"),
    ]))
    assert "Acme works on Sam" in line


def test_other_kind_to_self_uses_you_as_other() -> None:
    line = render_profile_line(_profile(relations=[
        _relation("other:WORKS_ON", to_self=True, holder_is_self_entity=False,
                  other="Acme", kind="other"),
    ]))
    assert "you works on Sam" in line


def test_other_kind_holder_false_to_self_is_you_verb_name() -> None:
    line = render_profile_line(_profile(
        name="sister",
        relations=[
            _relation("other:GAVE_AS_GIFT", to_self=True, holder_is_self_entity=False,
                      other="Acme", kind="other"),
        ],
    ))
    assert "you gave as gift sister" in line
    assert "other:" not in line
    assert "gave as gift you" not in line


def test_other_kind_holder_self_is_verb_and_other() -> None:
    line = render_profile_line(_profile(relations=[
        _relation("other:WORKS_ON", to_self=False, holder_is_self_entity=True,
                  other="Acme", kind="other"),
    ]))
    assert "works on Acme" in line


def test_other_kind_holder_false_is_other_verb_name() -> None:
    line = render_profile_line(_profile(
        name="suburbs",
        relations=[
            _relation("other:MOVED_BACK_TO", to_self=False, holder_is_self_entity=False,
                      other="Rachel", kind="other"),
        ],
    ))
    assert "Rachel moved back to suburbs" in line


def test_family_holder_self_to_self_is_of_you() -> None:
    line = render_profile_line(_profile(relations=[
        _relation("family:brother", to_self=True, holder_is_self_entity=True),
    ]))
    assert "family:brother of you" in line


def test_family_holder_self_other_is_of_other() -> None:
    line = render_profile_line(_profile(relations=[
        _relation("family:father", to_self=False, holder_is_self_entity=True, other="Lily"),
    ]))
    assert "family:father of Lily" in line


def test_non_family_holder_self_is_label_and_other() -> None:
    line = render_profile_line(_profile(relations=[
        _relation("works_at", to_self=False, holder_is_self_entity=True, other="Acme"),
    ]))
    assert "works_at Acme" in line


def test_non_family_holder_self_to_self_is_label_and_you() -> None:
    line = render_profile_line(_profile(relations=[
        _relation("manager_of", to_self=True, holder_is_self_entity=True),
    ]))
    assert "manager_of you" in line


def test_family_holder_false_other_holds_is_named_from_other_side() -> None:
    line = render_profile_line(_profile(relations=[
        _relation("family:father", to_self=False, holder_is_self_entity=False, other="Lily"),
    ]))
    assert "Sam's father: Lily" in line


def test_family_holder_false_to_self_is_named_from_you() -> None:
    line = render_profile_line(_profile(relations=[
        _relation("family:father", to_self=True, holder_is_self_entity=False, other="Lily"),
    ]))
    assert "Sam's father: you" in line


def test_non_family_holder_false_is_other_label_name() -> None:
    line = render_profile_line(_profile(relations=[
        _relation("manager_of", to_self=False, holder_is_self_entity=False, other="Lily"),
    ]))
    assert "Lily manager_of Sam" in line


def test_non_family_holder_false_to_self_is_you_label_name() -> None:
    line = render_profile_line(_profile(relations=[
        _relation("manager_of", to_self=True, holder_is_self_entity=False, other="Lily"),
    ]))
    assert "you manager_of Sam" in line


def test_relation_without_label_is_skipped() -> None:
    line = render_profile_line(_profile(relations=[_relation("", to_self=True, holder_is_self_entity=True)]))
    assert line == "[Profile] Sam (person)"


# --------------------------------------------------------------- state / changes


def test_state_is_attribute_equals_value() -> None:
    line = render_profile_line(_profile(state=[_state("status", "contractor")]))
    assert "status = contractor" in line


def test_proven_correction_kind_uses_changed() -> None:
    line = render_profile_line(_profile(state=[
        _state("status", "contractor", change_kind="corrected", previous_value="electrician"),
    ]))
    assert "status = contractor (corrected, was electrician)" in line


def test_proven_changed_kind_uses_changed() -> None:
    line = render_profile_line(_profile(state=[
        _state("status", "contractor", change_kind="changed", previous_value="electrician"),
    ]))
    assert "status = contractor (changed, was electrician)" in line


def test_proven_corrected_kind_says_corrected() -> None:
    line = render_profile_line(_profile(state=[
        _state("status", "contractor", change_kind="corrected", previous_value="electrician"),
    ]))
    assert "status = contractor (corrected, was electrician)" in line


@pytest.mark.parametrize("kind", ["ended", "disputed", "bogus", ""])
def test_unproven_change_kind_uses_neutral_wording(kind: str) -> None:
    line = render_profile_line(_profile(state=[
        _state("status", "contractor", change_kind=kind, previous_value="electrician"),
    ]))
    assert "status = contractor (no longer current, was electrician)" in line
    assert "corrected" not in line


def test_previous_value_absent_omits_was() -> None:
    line = render_profile_line(_profile(state=[
        _state("status", "contractor", change_kind="changed", previous_value=None),
    ]))
    assert "status = contractor (changed)" in line
    assert "was" not in line


def test_was_fallback_key_is_not_read() -> None:
    line = render_profile_line(_profile(state=[
        {"attribute": "status", "value": "contractor", "change_kind": "changed",
         "changed_at": None, "was": "electrician"},
    ]))
    assert "status = contractor (changed)" in line
    assert "electrician" not in line


def test_proven_set_is_changed_and_corrected() -> None:
    assert PROVEN_CHANGE_KINDS == frozenset({"changed", "corrected"})


def test_change_kind_absent_has_no_note() -> None:
    line = render_profile_line(_profile(state=[_state("mood", "calm", change_kind=None)]))
    assert line.endswith("mood = calm")
    assert "was" not in line and "current" not in line


# --------------------------------------------------------------- facts

def test_fact_with_replaced_text_notes_it() -> None:
    line = render_profile_line(_profile(facts=[{"text": "lives in Leeds", "replaced_text": "lives in York"}]))
    assert "lives in Leeds (was lives in York)" in line


def test_fact_without_replaced_text_is_plain() -> None:
    line = render_profile_line(_profile(facts=[{"text": "likes tea", "replaced_text": None}]))
    assert "likes tea" in line and "(was" not in line


# --------------------------------------------------------------- markers


def test_disputed_marker_appended() -> None:
    assert render_profile_line(_profile(disputed=True)).endswith("[disputed]")


def test_incomplete_marker_appended_after_disputed() -> None:
    line = render_profile_line(_profile(disputed=True, state_incomplete=True))
    assert line.endswith("[disputed] [incomplete]")


def test_markers_absent_when_flags_false() -> None:
    line = render_profile_line(_profile())
    assert "disputed" not in line and "incomplete" not in line


# --------------------------------------------------------------- whitespace / determinism


def test_whitespace_and_newlines_collapse_to_single_spaces() -> None:
    line = render_profile_line(_profile(
        name="Sam\n\n  Smith",
        state=[{"attribute": "status", "value": "a\nb", "change_kind": None, "changed_at": None}],
    ))
    assert "\n" not in line
    assert line == "[Profile] Sam Smith (person): status = a b"


def test_render_is_deterministic() -> None:
    profile = _profile(relations=[_relation("works_at", to_self=False, holder_is_self_entity=False, other="Acme")])
    assert render_profile_line(profile) == render_profile_line(profile)
