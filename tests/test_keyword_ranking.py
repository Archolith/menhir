"""Keyword tokenization, selection, database needles and BM25 ranking."""

from __future__ import annotations

import math

import pytest

from menhir.domain import keyword_ranking
from menhir.domain.keyword_ranking import (
    database_needles,
    rank,
    select_terms,
    tokenize,
)

pytestmark = pytest.mark.unit


def _rank(
    query: str,
    records: list[tuple[object, ...]],
    *,
    total: int | None = None,
    mean_lengths: tuple[float, ...] = (1.0,),
    limit: int = 10,
) -> list[tuple[str, float]]:
    terms = select_terms(query)
    if total is None:
        total = len(records)
    return rank(terms, records, total, mean_lengths, limit)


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
    assert select_terms("The alpha beta alpha") == ["alpha", "beta"]


def test_select_terms_keeps_all_terms_when_every_term_is_a_stopword() -> None:
    assert select_terms("the and of") == ["the", "and", "of"]


@pytest.mark.parametrize("query", ["", "   ... !? --"])
def test_select_terms_empty_and_punctuation_only_queries_return_nothing(query: str) -> None:
    assert select_terms(query) == []


def test_select_terms_caps_distinct_terms_at_128() -> None:
    query = " ".join(f"term{index}" for index in range(130))
    expected = [f"term{index}" for index in range(128)]
    assert select_terms(query) == expected


def test_select_terms_cap_applies_before_stopwords_are_dropped() -> None:
    query = " ".join(["the", "and"] + [f"term{index}" for index in range(130)])
    assert select_terms(query) == [f"term{index}" for index in range(126)]


def test_select_terms_cap_counts_distinct_terms_only() -> None:
    query = "dup " * 200 + " ".join(f"term{index}" for index in range(130))
    terms = select_terms(query)
    assert len(terms) == 128
    assert terms[0] == "dup"
    assert terms[-1] == "term126"


def test_database_needles_splits_on_unsafe_sigma_and_dotted_i() -> None:
    assert database_needles(["abc\u03c3d"]) == ["abc"]
    assert database_needles(["abc\u03c2d"]) == ["abc"]
    assert database_needles(["abc\u0130d"]) == ["abc"]
    assert database_needles(["ki\u0307"]) == ["k"]
    assert database_needles(["i\u0307"]) == [""]


def test_database_needles_empty_i_rule_and_deduplication() -> None:
    terms = select_terms("k\u0130")
    assert terms == ["ki\u0307"]
    assert database_needles(terms) == ["k"]
    assert database_needles(["\u03c3", "\u03c2", "ok"]) == ["", "ok"]
    assert database_needles(["abc\u03c3d", "safe", "abc", "safe"]) == ["abc", "safe"]


def test_database_needles_uses_extendable_unsafe_chars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        keyword_ranking,
        "UNSAFE_CHARS",
        keyword_ranking.UNSAFE_CHARS | {"x"},
    )
    assert database_needles(["axbcd"]) == ["bcd"]


def test_common_term_scores_below_rare_term() -> None:
    records = [
        ("common-1", "common"),
        ("common-2", "common"),
        ("common-3", "common"),
        ("rare", "rare"),
    ]
    out = _rank("common rare", records, mean_lengths=(1.0,))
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
    baseline = _rank("alpha beta gamma", records, mean_lengths=(3.0,))
    shuffled = _rank("alpha beta gamma", list(reversed(records)), mean_lengths=(3.0,))
    assert shuffled == baseline

    renamed = [(f"new-{uuid}", *fields) for uuid, *fields in records]
    renamed_out = _rank("alpha beta gamma", renamed, mean_lengths=(3.0,))
    assert [score for _, score in renamed_out] == pytest.approx(
        [score for _, score in baseline]
    )
    assert [uuid.removeprefix("new-") for uuid, _ in renamed_out] == [
        uuid for uuid, _ in baseline
    ]


def test_rank_falls_back_to_uuid_for_equal_texts() -> None:
    records = [("b", "alpha"), ("a", "alpha")]
    out = _rank("alpha", records, mean_lengths=(1.0,))
    assert [uuid for uuid, _ in out] == ["a", "b"]
    assert out[0][1] == out[1][1]


def test_rank_breaks_score_ties_by_field_texts_in_field_order() -> None:
    records = [
        ("a", "b", "alpha"),
        ("z", "a", "alpha"),
    ]
    out = _rank("alpha", records, mean_lengths=(1.0, 1.0))
    assert [uuid for uuid, _ in out] == ["z", "a"]


def test_rank_total_below_candidate_count_uses_candidate_count() -> None:
    records = [("a", "alpha"), ("b", "beta"), ("c", "gamma")]
    low = _rank("alpha beta gamma", records, total=0, mean_lengths=(1.0,))
    normal = _rank("alpha beta gamma", records, total=3, mean_lengths=(1.0,))
    assert low == normal
    assert len(low) == 3


def test_rank_scores_bm25_over_fields_and_terms() -> None:
    records = [("doc", "alpha alpha", "beta")]
    out = _rank(
        "alpha beta",
        records,
        total=4,
        mean_lengths=(2.0, 1.0),
        limit=1,
    )
    idf = math.log(1.0 + (4 - 1 + 0.5) / (1 + 0.5))
    norm_alpha = 1.2 * (1.0 - 0.75 + 0.75 * 2.0 / 2.0)
    norm_beta = 1.2 * (1.0 - 0.75 + 0.75 * 1.0 / 1.0)
    expected = math.fsum(
        [
            idf * 2.0 / (2.0 + norm_alpha),
            idf * 1.0 / (1.0 + norm_beta),
        ]
    )
    assert out[0][1] == pytest.approx(expected)


def test_rank_stopword_adds_nothing_to_the_score_and_never_selects() -> None:
    records = [
        ("only-stopword", "the"),
        ("with-stopword", "the alpha"),
        ("plain", "alpha beta"),
    ]
    out = _rank("the alpha", records, total=3, mean_lengths=(2.0,))
    scores = dict(out)
    assert "only-stopword" not in scores
    assert scores["with-stopword"] == pytest.approx(scores["plain"])


def test_rank_stopword_does_not_reverse_the_order_of_two_rows() -> None:
    records = [
        ("has-stopword", "the alpha"),
        ("no-stopword", "beta filler"),
    ]
    out = _rank("the alpha beta", records, total=10, mean_lengths=(2.0,))
    assert [uuid for uuid, _ in out] == ["no-stopword", "has-stopword"]
    assert out[0][1] == pytest.approx(out[1][1])


def test_rank_all_stopword_query_still_selects_and_scores() -> None:
    records = [("a", "the"), ("b", "of"), ("c", "alpha")]
    out = _rank("the and of", records, mean_lengths=(1.0,))
    assert sorted(uuid for uuid, _ in out) == ["a", "b"]
    assert all(score > 0 for _, score in out)


def test_rank_treats_non_str_fields_as_empty() -> None:
    records = [
        ("mixed", None, "alpha"),
        ("string", "alpha", 7),
        ("non-str", 123, None),
    ]
    out = _rank("alpha", records, mean_lengths=(1.0, 1.0))
    assert [uuid for uuid, _ in out] == ["mixed", "string"]
    assert out[0][1] == pytest.approx(out[1][1])


def test_rank_non_positive_limit_returns_nothing() -> None:
    records = [("a", "alpha")]
    assert _rank("alpha", records, limit=0) == []
    assert _rank("alpha", records, limit=-5) == []
