"""Keyword tokenization, selection, database needles and BM25 ranking."""

from __future__ import annotations

import math

import pytest

from menhir.domain import keyword_ranking
from menhir.domain.keyword_ranking import (
    FieldStatistics,
    LaneStatistics,
    StatisticsBuilder,
    database_needles,
    rank,
    rounded_length,
    select_terms,
    tokenize,
)

pytestmark = pytest.mark.unit


def _statistics(
    records: list[tuple[object, ...]],
    field_count: int = 1,
) -> LaneStatistics:
    builder = StatisticsBuilder(field_count)
    builder.add(records)
    return builder.build()


def _rank(
    query: str,
    records: list[tuple[object, ...]],
    *,
    statistics: LaneStatistics | None = None,
    field_count: int = 1,
    limit: int = 10,
    match_stop_words: bool = False,
) -> list[tuple[str, float]]:
    terms = select_terms(query)
    if statistics is None:
        statistics = _statistics(records, field_count)
    return rank(terms, records, statistics, limit, match_stop_words=match_stop_words)


def test_tokenize_keeps_apostrophe_dotted_decimal_and_snake_case() -> None:
    assert tokenize("Server's release.py 3.14 snake_case") == [
        "server's",
        "release.py",
        "3.14",
        "snake_case",
    ]


def test_tokenize_keeps_curly_apostrophe_and_colon_connectives() -> None:
    assert tokenize("don\u2019t foo:bar") == ["don\u2019t", "foo:bar"]


def test_tokenize_splits_han_and_hiragana_to_single_characters() -> None:
    assert tokenize("abc漢字def") == ["abc", "漢", "字", "def"]
    assert tokenize("あいう") == ["あ", "い", "う"]


def test_tokenize_keeps_katakana_and_hangul_runs_whole() -> None:
    assert tokenize("カタカナ テスト") == ["カタカナ", "テスト"]
    assert tokenize("한글") == ["한글"]
    assert tokenize("abcカタカナdef") == ["abcカタカナdef"]


def test_tokenize_keeps_combining_marks_attached() -> None:
    assert tokenize("cafe\u0301") == ["cafe\u0301"]
    assert tokenize("a\u0301b") == ["a\u0301b"]
    assert tokenize("漢\u0301字") == ["漢\u0301", "字"]
    assert tokenize("あ\u3099い") == ["あ\u3099", "い"]
    assert tokenize("カ\u3099") == ["カ\u3099"]
    assert tokenize("हिन्दी") == ["हिन्दी"]


def test_tokenize_never_emits_a_mark_on_its_own() -> None:
    assert tokenize("\u0301") == []
    assert tokenize("\u0301abc") == ["abc"]


def test_tokenize_joins_across_marks_before_a_connector() -> None:
    assert tokenize("cafe\u0301.txt") == ["cafe\u0301.txt"]
    assert tokenize("3\u0301.5") == ["3\u0301.5"]
    assert tokenize("a\u0301'b") == ["a\u0301'b"]
    assert tokenize("a.\u0301b") == ["a", "b"]


def test_tokenize_never_joins_a_connector_across_cjk() -> None:
    assert tokenize("foo.\u6f22") == ["foo", "\u6f22"]
    assert tokenize("\u6f22.a") == ["\u6f22", "a"]
    assert tokenize("a.\u6f22b") == ["a", "\u6f22", "b"]
    assert tokenize("3.\u6f22") == ["3", "\u6f22"]


def test_tokenize_connector_needs_the_matching_base_on_both_sides() -> None:
    assert tokenize("3.5a") == ["3.5a"]
    assert tokenize("a.1") == ["a", "1"]
    assert tokenize("_'\u00e9") == ["_", "\u00e9"]


def test_select_terms_deduplicates_and_drops_stopwords() -> None:
    terms = select_terms("The alpha beta alpha")
    assert terms.match == ("alpha", "beta")
    assert terms.stop == ("the",)
    assert dict(terms.counts) == {"the": 1, "alpha": 2, "beta": 1}


def test_select_terms_keeps_all_terms_when_every_term_is_a_stopword() -> None:
    terms = select_terms("the and of")
    assert terms.match == ("the", "and", "of")
    assert terms.stop == ()
    assert dict(terms.counts) == {"the": 1, "and": 1, "of": 1}


@pytest.mark.parametrize("query", ["", "   ... !? --"])
def test_select_terms_empty_and_punctuation_only_queries_return_nothing(query: str) -> None:
    terms = select_terms(query)
    assert terms.match == ()
    assert terms.stop == ()
    assert dict(terms.counts) == {}
    assert not terms


def test_select_terms_caps_distinct_terms_at_128() -> None:
    query = " ".join(f"term{index}" for index in range(130))
    expected = tuple(f"term{index}" for index in range(128))
    terms = select_terms(query)
    assert terms.match == expected
    assert terms.stop == ()
    assert tuple(terms.counts) == expected


def test_select_terms_cap_applies_before_stopwords_are_dropped() -> None:
    query = " ".join(["the", "and"] + [f"term{index}" for index in range(130)])
    terms = select_terms(query)
    assert terms.match == tuple(f"term{index}" for index in range(126))
    assert terms.stop == ("the", "and")
    assert len(terms.counts) == 128


def test_select_terms_cap_counts_distinct_terms_only() -> None:
    query = "dup " * 200 + " ".join(f"term{index}" for index in range(130))
    terms = select_terms(query)
    assert len(terms.match) == 128
    assert terms.match[0] == "dup"
    assert terms.match[-1] == "term126"
    assert terms.counts["dup"] == 200


def test_select_terms_cap_keeps_counting_repeats_of_kept_words() -> None:
    words = [f"term{index}" for index in range(130)]
    query = " ".join(words + ["term0", "term127", "term128", "term0"])
    terms = select_terms(query)
    assert terms.match == tuple(f"term{index}" for index in range(128))
    assert terms.stop == ()
    assert terms.counts["term0"] == 3
    assert terms.counts["term127"] == 2
    assert "term128" not in terms.counts
    assert len(terms.counts) == 128


def test_database_needles_splits_on_unsafe_sigma_and_dotted_i() -> None:
    assert database_needles(["abc\u03c3d"]) == ["abc"]
    assert database_needles(["abc\u03c2d"]) == ["abc"]
    assert database_needles(["abc\u0130d"]) == ["abc"]
    assert database_needles(["ki\u0307"]) == ["k"]
    assert database_needles(["i\u0307"]) == [""]


def test_database_needles_empty_i_rule_and_deduplication() -> None:
    terms = select_terms("k\u0130")
    assert terms.match == ("ki\u0307",)
    assert database_needles(terms.match) == ["k"]
    assert database_needles(["\u03c3", "\u03c2", "ok"]) == ["", "ok"]
    assert database_needles(["abc\u03c3d", "safe", "abc", "safe"]) == ["abc", "safe"]


def test_database_needles_uses_extendable_unsafe_chars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        keyword_ranking,
        "UNSAFE_CHARS",
        keyword_ranking.UNSAFE_CHARS | {"x"},
    )
    assert database_needles(["axbcd"]) == ["bcd"]


def test_rounded_length_matches_lucene_rounding() -> None:
    # Expected values come from v = L - 24, s = v.bit_length() - 4,
    # 24 + ((v >> s) << s); lengths below 40 stay exact.
    expected = [
        (39, 39),
        (40, 40),
        (41, 40),
        (55, 54),
        (56, 56),
        (100, 96),
        (1000, 984),
    ]
    for length, rounded in expected:
        assert rounded_length(length) == rounded


def test_common_term_scores_below_rare_term() -> None:
    records = [
        ("common-1", "common"),
        ("common-2", "common"),
        ("common-3", "common"),
        ("rare", "rare"),
    ]
    out = _rank("common rare", records)
    assert [uuid for uuid, _ in out] == ["rare", "common-1", "common-2", "common-3"]
    scores = dict(out)
    assert scores["rare"] > scores["common-1"]


def test_rank_order_is_stable_when_records_are_shuffled_and_uuids_change() -> None:
    records = [
        ("u1", "alpha alpha beta"),
        ("u2", "alpha beta beta"),
        ("u3", "beta gamma"),
        ("u4", "alpha gamma gamma"),
    ]
    statistics = _statistics(records)
    baseline = _rank("alpha beta gamma", records, statistics=statistics)
    shuffled = _rank(
        "alpha beta gamma",
        list(reversed(records)),
        statistics=statistics,
    )
    assert shuffled == baseline

    renamed = [(f"new-{uuid}", *fields) for uuid, *fields in records]
    renamed_out = _rank("alpha beta gamma", renamed, statistics=statistics)
    assert [score for _, score in renamed_out] == pytest.approx(
        [score for _, score in baseline]
    )
    assert [uuid.removeprefix("new-") for uuid, _ in renamed_out] == [
        uuid for uuid, _ in baseline
    ]


def test_rank_scores_are_independent_of_record_order() -> None:
    records = [
        ("first", "alpha alpha", "beta"),
        ("second", "absent", "beta beta"),
        ("third", "alpha", "absent"),
    ]
    statistics = LaneStatistics(
        fields=(
            FieldStatistics(10, 2.0, {hash("alpha"): 3, hash("beta"): 2}),
            FieldStatistics(10, 2.0, {hash("beta"): 4}),
        )
    )
    baseline = dict(_rank("alpha beta", records, statistics=statistics))
    reversed_scores = dict(
        _rank("alpha beta", list(reversed(records)), statistics=statistics)
    )
    assert reversed_scores.keys() == baseline.keys()
    for uuid, score in baseline.items():
        assert reversed_scores[uuid] == pytest.approx(score)


def test_rank_falls_back_to_uuid_for_equal_texts() -> None:
    records = [("b", "alpha"), ("a", "alpha")]
    out = _rank("alpha", records)
    assert [uuid for uuid, _ in out] == ["a", "b"]
    assert out[0][1] == out[1][1]


def test_rank_breaks_score_ties_by_field_texts_in_field_order() -> None:
    records = [
        ("a", "b", "alpha"),
        ("z", "a", "alpha"),
    ]
    out = _rank("alpha", records, field_count=2)
    assert [uuid for uuid, _ in out] == ["z", "a"]


def test_rank_total_below_candidate_count_uses_candidate_count() -> None:
    records = [("a", "alpha"), ("b", "beta"), ("c", "gamma")]
    low = _rank(
        "alpha beta gamma",
        records,
        statistics=LaneStatistics((FieldStatistics(0, 1.0, {}),)),
    )
    normal = _rank(
        "alpha beta gamma",
        records,
        statistics=LaneStatistics((FieldStatistics(3, 1.0, {}),)),
    )
    assert low == normal
    assert len(low) == 3


def test_rank_scores_bm25_over_fields_and_terms() -> None:
    records = [("doc", "alpha alpha", "beta")]
    statistics = LaneStatistics(
        fields=(
            FieldStatistics(4, 2.0, {hash("alpha"): 1}),
            FieldStatistics(4, 1.0, {hash("beta"): 1}),
        )
    )
    out = _rank("alpha beta", records, statistics=statistics, limit=1)
    idf = math.log(1.0 + (4 - 1 + 0.5) / (1 + 0.5))
    norm_alpha = 1.2 * (0.25 + 0.75 * rounded_length(2) / 2.0)
    norm_beta = 1.2 * (0.25 + 0.75 * rounded_length(1) / 1.0)
    expected = math.fsum(
        [
            idf * 2.0 / (2.0 + norm_alpha),
            idf * 1.0 / (1.0 + norm_beta),
        ]
    )
    assert out[0][1] == pytest.approx(expected)


def test_rank_bm25_uses_whole_database_statistics() -> None:
    records = [
        ("d1", "alpha alpha beta"),
        ("d2", "alpha gamma"),
    ]
    statistics = LaneStatistics(
        fields=(
            FieldStatistics(
                100,
                4.0,
                {hash("alpha"): 50, hash("beta"): 10},
            ),
        )
    )
    out = dict(_rank("alpha beta", records, statistics=statistics))
    idf_alpha = math.log(1.0 + (100 - 50 + 0.5) / (50 + 0.5))
    idf_beta = math.log(1.0 + (100 - 10 + 0.5) / (10 + 0.5))
    norm_d1 = 1.2 * (0.25 + 0.75 * rounded_length(3) / 4.0)
    norm_d2 = 1.2 * (0.25 + 0.75 * rounded_length(2) / 4.0)
    expected_d1 = math.fsum(
        [
            2.0 * idf_alpha / (2.0 + norm_d1),
            1.0 * idf_beta / (1.0 + norm_d1),
        ]
    )
    expected_d2 = idf_alpha / (1.0 + norm_d2)
    assert out["d1"] == pytest.approx(expected_d1)
    assert out["d2"] == pytest.approx(expected_d2)
    assert out["d1"] > out["d2"]


def test_rank_bm25_rounds_long_field_lengths_like_lucene() -> None:
    # Field of 41 tokens: v = 41 - 24 = 17, s = 17.bit_length() - 4 = 1,
    # rounded = 24 + ((17 >> 1) << 1) = 40, so Lucene's BM25 uses 40, not 41.
    # k1 = 1.2, b = 0.75, mean = 41, tf = 41, idf = log(1 + (100 - 10 + 0.5) / 10.5)
    # = 2.2637452596777816.
    # norm(40) = 1.2 * (1 - 0.75 + 0.75 * 40 / 41) = 1.1780487804878048
    # score(40) = 41 * idf / (41 + norm(40)) = 2.200518002381513
    # norm(41) = 1.2 * (1 - 0.75 + 0.75 * 41 / 41) = 1.2
    # score(41) = 41 * idf / (41 + 1.2) = 2.1993733565589819
    records = [("doc", " ".join(["alpha"] * 41))]
    statistics = LaneStatistics(fields=(FieldStatistics(100, 41.0, {hash("alpha"): 10}),))
    out = _rank("alpha", records, statistics=statistics, limit=1)
    assert out[0][1] == pytest.approx(2.200518002381513)
    assert out[0][1] != pytest.approx(2.1993733565589819)


def test_rank_repeated_query_word_counts_twice() -> None:
    records = [("doc", "alpha alpha beta")]
    statistics = LaneStatistics(
        fields=(
            FieldStatistics(
                4,
                3.0,
                {hash("alpha"): 1, hash("beta"): 1},
            ),
        )
    )
    terms = select_terms("alpha alpha beta")
    assert terms.counts["alpha"] == 2
    out = _rank("alpha alpha beta", records, statistics=statistics)
    idf = math.log(1.0 + (4 - 1 + 0.5) / (1 + 0.5))
    norm = 1.2 * (0.25 + 0.75 * rounded_length(3) / 3.0)
    expected = math.fsum(
        [
            2.0 * idf * 2.0 / (2.0 + norm),
            1.0 * idf * 1.0 / (1.0 + norm),
        ]
    )
    assert out[0][1] == pytest.approx(expected)


def test_rank_stopword_scores_and_selects_only_with_match_stop_words() -> None:
    records = [
        ("only-stopword", "the"),
        ("with-stopword", "the alpha"),
        ("plain", "alpha beta"),
    ]
    statistics = LaneStatistics(
        fields=(
            FieldStatistics(
                3,
                2.0,
                {hash("the"): 2, hash("alpha"): 2},
            ),
        )
    )
    out = _rank("the alpha", records, statistics=statistics)
    scores = dict(out)
    assert "only-stopword" not in scores
    idf = math.log(1.0 + (3 - 2 + 0.5) / (2 + 0.5))
    norm = 1.2 * (0.25 + 0.75 * rounded_length(2) / 2.0)
    assert scores["plain"] == pytest.approx(idf / (1.0 + norm))
    assert scores["with-stopword"] == pytest.approx(
        math.fsum([idf / (1.0 + norm), idf / (1.0 + norm)])
    )
    assert scores["with-stopword"] > scores["plain"]

    with_stops = dict(
        _rank("the alpha", records, statistics=statistics, match_stop_words=True)
    )
    assert set(with_stops) == {"only-stopword", "with-stopword", "plain"}
    norm_one = 1.2 * (0.25 + 0.75 * rounded_length(1) / 2.0)
    assert with_stops["only-stopword"] == pytest.approx(idf / (1.0 + norm_one))


def test_rank_stopword_lifts_row_holding_it() -> None:
    records = [
        ("has-stopword", "the alpha"),
        ("no-stopword", "beta filler"),
    ]
    statistics = LaneStatistics((FieldStatistics(10, 2.0, {}),))
    out = _rank("the alpha beta", records, statistics=statistics)
    assert [uuid for uuid, _ in out] == ["has-stopword", "no-stopword"]
    idf = math.log(1.0 + (10 - 1 + 0.5) / (1 + 0.5))
    norm = 1.2 * (0.25 + 0.75 * rounded_length(2) / 2.0)
    assert out[0][1] == pytest.approx(2.0 * idf / (1.0 + norm))
    assert out[1][1] == pytest.approx(idf / (1.0 + norm))
    assert out[0][1] > out[1][1]


def test_rank_all_stopword_query_still_selects_and_scores() -> None:
    records = [("a", "the"), ("b", "of"), ("c", "alpha")]
    out = _rank("the and of", records)
    assert sorted(uuid for uuid, _ in out) == ["a", "b"]
    assert all(score > 0 for _, score in out)


def test_rank_missing_statistics_fall_back_to_live_candidate_counts() -> None:
    records = [
        ("a", "alpha alpha beta"),
        ("b", "alpha gamma"),
    ]
    statistics = LaneStatistics((FieldStatistics(0, 0.0, {}),))
    out = dict(_rank("alpha beta", records, statistics=statistics))
    idf_alpha = math.log(1.0 + (2 - 2 + 0.5) / (2 + 0.5))
    idf_beta = math.log(1.0 + (2 - 1 + 0.5) / (1 + 0.5))
    norm_a = 1.2 * (0.25 + 0.75 * rounded_length(3) / 2.5)
    norm_b = 1.2 * (0.25 + 0.75 * rounded_length(2) / 2.5)
    expected_a = math.fsum(
        [
            2.0 * idf_alpha / (2.0 + norm_a),
            idf_beta / (1.0 + norm_a),
        ]
    )
    expected_b = idf_alpha / (1.0 + norm_b)
    assert out["a"] == pytest.approx(expected_a)
    assert out["b"] == pytest.approx(expected_b)
    built = dict(_rank("alpha beta", records, statistics=_statistics(records)))
    assert built.keys() == out.keys()
    for uuid, score in out.items():
        assert built[uuid] == pytest.approx(score)


def test_rank_stale_statistics_are_raised_by_live_candidate_counts() -> None:
    records = [
        ("a", "alpha"),
        ("b", "alpha"),
        ("c", "alpha"),
    ]
    statistics = LaneStatistics(
        fields=(FieldStatistics(1, 1.0, {hash("alpha"): 1}),)
    )
    out = dict(_rank("alpha", records, statistics=statistics))
    idf = math.log(1.0 + (3 - 3 + 0.5) / (3 + 0.5))
    norm = 1.2 * (0.25 + 0.75 * rounded_length(1) / 1.0)
    for uuid in ("a", "b", "c"):
        assert out[uuid] == pytest.approx(idf / (1.0 + norm))


def test_statistics_builder_uses_int_keys_and_drops_single_row_words() -> None:
    records = [
        ("a", "shared unique", "left left"),
        ("b", "shared other", "right left"),
    ]
    builder = StatisticsBuilder(2)
    builder.add(records)
    statistics = builder.build()
    for field in statistics.fields:
        assert all(isinstance(key, int) for key in field.frequencies)
    first, second = statistics.fields
    assert first.documents == 2
    assert first.mean_length == pytest.approx(2.0)
    assert dict(first.frequencies) == {hash("shared"): 2}
    assert second.documents == 2
    assert second.mean_length == pytest.approx(2.0)
    assert dict(second.frequencies) == {hash("left"): 2}


def test_rank_treats_non_str_fields_as_empty() -> None:
    records = [
        ("mixed", None, "alpha"),
        ("string", "alpha", 7),
        ("non-str", 123, None),
    ]
    out = _rank("alpha", records, field_count=2)
    assert [uuid for uuid, _ in out] == ["mixed", "string"]
    assert out[0][1] == pytest.approx(out[1][1])


def test_rank_non_positive_limit_returns_nothing() -> None:
    records = [("a", "alpha")]
    assert _rank("alpha", records, limit=0) == []
    assert _rank("alpha", records, limit=-5) == []
