import pytest

from menhir.domain import identity_match as im
from menhir.domain.identity_match import MatchResult, score_identity_match

pytestmark = pytest.mark.unit


def _score(
    *,
    extracted_name: str = "Sam",
    extracted_summary: str = "",
    candidate_name: str = "Sam",
    candidate_surfaces: tuple[tuple[str, str | None], ...] = (),
    candidate_summary: str = "",
) -> MatchResult:
    return score_identity_match(
        extracted_name=extracted_name,
        extracted_summary=extracted_summary,
        candidate_name=candidate_name,
        candidate_surfaces=candidate_surfaces,
        candidate_summary=candidate_summary,
    )


# --------------------------------------------------------------- name classes
def test_name_relation_phrase_wins_first() -> None:
    result = _score(extracted_name="my brother", candidate_name="Sam")
    assert result.reasons[0] == im.NAME_RELATION_PHRASE
    assert result.score == 0
    assert result.band == im.BAND_LOW


def test_name_exact_scores_three_and_high() -> None:
    result = _score(extracted_name="Sam", candidate_name="Sam")
    assert result.reasons == (im.NAME_EXACT, im.RELATION_UNKNOWN)
    assert result.score == 3
    assert result.band == im.BAND_HIGH


@pytest.mark.parametrize("separator", ["\u2010", "\u2011", " - "])
def test_possessive_in_law_does_not_boost_identity_match(separator: str) -> None:
    result = _score(
        extracted_summary=separator.join(("my brother", "in", "law\u2019s wife")),
        candidate_surfaces=(("Sam", "brother"),),
    )
    assert result.reasons == (im.NAME_EXACT, im.RELATION_UNKNOWN)
    assert result.score == 3


def test_name_exact_ignores_case_and_punctuation() -> None:
    result = _score(extracted_name="  SAM!  ", candidate_name="sam")
    assert result.reasons[0] == im.NAME_EXACT


def test_name_exact_matches_a_surface_name() -> None:
    result = _score(
        extracted_name="Sam Lee",
        candidate_name="Samantha Lee",
        candidate_surfaces=(("Sam Lee", None),),
    )
    assert result.reasons[0] == im.NAME_EXACT


def test_name_alias_scores_two_and_medium() -> None:
    result = _score(extracted_name="Sam", candidate_name="Sam Lee")
    assert result.reasons == (im.NAME_ALIAS, im.RELATION_UNKNOWN)
    assert result.score == 2
    assert result.band == im.BAND_MEDIUM


def test_name_alias_matches_a_surface_name() -> None:
    result = _score(
        extracted_name="Sam Lee",
        candidate_name="Samantha",
        candidate_surfaces=(("Sam", None),),
    )
    assert result.reasons[0] == im.NAME_ALIAS


def test_name_near_lan_land_is_low() -> None:
    result = _score(extracted_name="Lan", candidate_name="Land")
    assert result.reasons == (im.NAME_NEAR, im.RELATION_UNKNOWN)
    assert result.score == 1
    assert result.band == im.BAND_LOW


def test_name_near_hanson_hansen() -> None:
    result = _score(extracted_name="Hanson", candidate_name="Hansen")
    assert result.reasons[0] == im.NAME_NEAR
    assert result.score == 1


def test_name_near_allows_two_edits_for_long_names() -> None:
    result = _score(extracted_name="Alexandria", candidate_name="Alexandrea")
    assert result.reasons[0] == im.NAME_NEAR


def test_name_near_rejects_short_names() -> None:
    result = _score(extracted_name="Al", candidate_name="Bo")
    assert result.reasons[0] == im.NAME_NONE


def test_name_none_scores_zero() -> None:
    result = _score(extracted_name="Sam", candidate_name="Patricia")
    assert result.reasons == (im.NAME_NONE, im.RELATION_UNKNOWN)
    assert result.score == 0
    assert result.band == im.BAND_LOW


# --------------------------------------------------------------- relation outcomes
def test_relation_unknown_when_either_side_has_no_roles() -> None:
    result = _score(
        extracted_name="Sam",
        candidate_name="Sam",
        candidate_surfaces=(("Sam", "brother"),),
    )
    assert result.reasons[1] == im.RELATION_UNKNOWN
    assert result.score == 3


def test_relation_agree_on_equal_roles() -> None:
    result = _score(
        extracted_name="Sam",
        extracted_summary="my brother Sam",
        candidate_name="Sam",
        candidate_surfaces=(("Sam", "brother"),),
    )
    assert result.reasons == (im.NAME_EXACT, im.RELATION_AGREE)
    assert result.score == 5
    assert result.band == im.BAND_HIGH


def test_relation_agree_sibling_vs_brother() -> None:
    result = _score(
        extracted_name="Sam",
        extracted_summary="my sibling Sam",
        candidate_name="Sam",
        candidate_surfaces=(("Sam", "brother"),),
    )
    assert result.reasons[1] == im.RELATION_AGREE
    assert result.score == 5


def test_relation_agree_partner_vs_girlfriend() -> None:
    result = _score(
        extracted_name="Sam",
        extracted_summary="my partner Sam",
        candidate_name="Sam",
        candidate_surfaces=(("Sam", "girlfriend"),),
    )
    assert result.reasons[1] == im.RELATION_AGREE


def test_relation_conflict_brother_vs_sister_forces_low() -> None:
    result = _score(
        extracted_name="Sam",
        extracted_summary="my brother Sam",
        candidate_name="Sam",
        candidate_surfaces=(("Sam", "sister"),),
    )
    assert result.reasons == (im.NAME_EXACT, im.RELATION_CONFLICT)
    assert result.score == 3
    assert result.band == im.BAND_LOW


def test_relation_conflict_ignores_a_high_total() -> None:
    result = _score(
        extracted_name="Sam",
        extracted_summary="my brother Sam works at the harbor",
        candidate_name="Sam",
        candidate_surfaces=(("Sam", "sister"),),
        candidate_summary="Sam works at the harbor",
    )
    assert result.reasons == (im.NAME_EXACT, im.RELATION_CONFLICT, im.CONTEXT_OVERLAP)
    assert result.score == 4
    assert result.band == im.BAND_LOW


def test_relation_mismatch_friend_vs_coworker() -> None:
    result = _score(
        extracted_name="Sam",
        extracted_summary="my friend Sam",
        candidate_name="Sam",
        candidate_surfaces=(("Sam", "coworker"),),
    )
    assert result.reasons == (im.NAME_EXACT, im.RELATION_MISMATCH)
    assert result.score == 2
    assert result.band == im.BAND_MEDIUM


def test_relation_mismatch_can_drive_the_score_negative() -> None:
    result = _score(
        extracted_name="Sam",
        extracted_summary="my friend Sam",
        candidate_name="Patricia",
        candidate_surfaces=(("Patricia", "coworker"),),
    )
    assert result.reasons == (im.NAME_NONE, im.RELATION_MISMATCH)
    assert result.score == -1
    assert result.band == im.BAND_LOW


def test_relation_phrase_in_the_extracted_name_counts_as_a_role() -> None:
    result = _score(
        extracted_name="my brother",
        extracted_summary="",
        candidate_name="Sam",
        candidate_surfaces=(("Sam", "brother"),),
    )
    assert result.reasons == (im.NAME_RELATION_PHRASE, im.RELATION_AGREE)
    assert result.score == 2
    assert result.band == im.BAND_MEDIUM


def test_relation_phrase_against_a_name_with_no_roles_is_low() -> None:
    result = _score(extracted_name="my brother", candidate_name="Sam")
    assert result.reasons == (im.NAME_RELATION_PHRASE, im.RELATION_UNKNOWN)
    assert result.score == 0
    assert result.band == im.BAND_LOW


# --------------------------------------------------------------- context overlap
def test_context_overlap_adds_one_point() -> None:
    result = _score(
        extracted_name="Sam",
        extracted_summary="Sam works at the harbor",
        candidate_name="Sam",
        candidate_summary="Sam works at the harbor",
    )
    assert result.reasons == (im.NAME_EXACT, im.RELATION_UNKNOWN, im.CONTEXT_OVERLAP)
    assert result.score == 4
    assert result.band == im.BAND_HIGH


def test_context_overlap_off_when_summaries_differ() -> None:
    result = _score(
        extracted_name="Sam",
        extracted_summary="Sam works at the harbor",
        candidate_name="Sam",
        candidate_summary="Paints landscapes",
    )
    assert im.CONTEXT_OVERLAP not in result.reasons
    assert result.score == 3


def test_context_overlap_off_when_a_summary_is_empty() -> None:
    result = _score(
        extracted_name="Sam",
        extracted_summary="",
        candidate_name="Sam",
        candidate_summary="Sam works at the harbor",
    )
    assert im.CONTEXT_OVERLAP not in result.reasons
    assert result.score == 3


def test_context_overlap_off_when_only_stopwords_are_shared() -> None:
    result = _score(
        extracted_name="Sam",
        extracted_summary="the and for",
        candidate_name="Sam",
        candidate_summary="the and for",
    )
    assert im.CONTEXT_OVERLAP not in result.reasons
    assert result.score == 3


# --------------------------------------------------------------- band boundaries
def test_band_boundary_zero_is_low() -> None:
    result = _score(extracted_name="Sam", candidate_name="Patricia")
    assert result.score == 0
    assert result.band == im.BAND_LOW


def test_band_boundary_one_is_low() -> None:
    result = _score(extracted_name="Lan", candidate_name="Land")
    assert result.score == 1
    assert result.band == im.BAND_LOW


def test_band_boundary_two_is_medium() -> None:
    result = _score(extracted_name="Sam", candidate_name="Sam Lee")
    assert result.score == 2
    assert result.band == im.BAND_MEDIUM


def test_band_boundary_three_is_high() -> None:
    result = _score(extracted_name="Sam", candidate_name="Sam")
    assert result.score == 3
    assert result.band == im.BAND_HIGH


def test_band_boundary_four_is_high() -> None:
    result = _score(
        extracted_name="Sam",
        extracted_summary="Sam works at the harbor",
        candidate_name="Sam",
        candidate_summary="Sam works at the harbor",
    )
    assert result.score == 4
    assert result.band == im.BAND_HIGH


# --------------------------------------------------------------- module surface
def test_result_is_frozen() -> None:
    result = _score()
    with pytest.raises(Exception):
        result.score = 99  # type: ignore[misc]


def test_reason_codes_are_lowercase_names() -> None:
    assert im.NAME_RELATION_PHRASE == "name_relation_phrase"
    assert im.NAME_EXACT == "name_exact"
    assert im.NAME_ALIAS == "name_alias"
    assert im.NAME_NEAR == "name_near"
    assert im.NAME_NONE == "name_none"
    assert im.RELATION_UNKNOWN == "relation_unknown"
    assert im.RELATION_AGREE == "relation_agree"
    assert im.RELATION_CONFLICT == "relation_conflict"
    assert im.RELATION_MISMATCH == "relation_mismatch"
    assert im.CONTEXT_OVERLAP == "context_overlap"
    assert im.EVIDENCE_UNAVAILABLE == "evidence_unavailable"


def test_candidate_named_by_relation_counts_as_its_role() -> None:
    result = score_identity_match(
        extracted_name="my sister",
        extracted_summary="",
        candidate_name="my brother",
        candidate_surfaces=(),
        candidate_summary="",
    )
    assert "relation_conflict" in result.reasons
    assert result.band == "low"


def test_exported_in_all() -> None:
    assert "score_identity_match" in im.__all__
    assert "MatchResult" in im.__all__
