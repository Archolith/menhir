"""Keyword tokenization, term selection, database prefiltering and BM25 ranking.

Pure lexical helpers for the keyword lane: Python tokenizes and ranks, while the
database only narrows candidates with a case-insensitive substring filter.
Ranking follows Neo4j's Lucene BM25 formula over whole-database statistics that
the caller passes in, so a score never depends on which rows were returned.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from functools import cache
from types import MappingProxyType
from typing import Iterable, Mapping, Sequence

STOP = set(
    "a is the an and are as at be but by for if in into it no not of on or such "
    "that their then there these they this to was will with".split()
)

# Characters whose case mapping may differ between Python and the database's
# toLower.  A database needle may not contain any of them.
UNSAFE_CHARS: set[str] = {"\u03c3", "\u03c2", "\u0130", "\u0307"}

_MAX_QUERY_TERMS = 128
_BM25_K1 = 1.2
_BM25_B = 0.75

# Han and Hiragana characters are tokenized one character at a time.  Katakana,
# Hangul and every other script remain part of the ordinary word run.
_CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x2E80, 0x2EFF),  # CJK Radicals Supplement
    (0x2F00, 0x2FDF),  # Kangxi Radicals
    (0x3005, 0x3005),  # Ideographic iteration mark
    (0x3007, 0x3007),  # Ideographic number zero
    (0x3021, 0x3029),  # Hangzhou numerals
    (0x3041, 0x3096),  # Hiragana letters
    (0x309D, 0x309F),  # Hiragana iteration marks and digraph
    (0x3400, 0x4DBF),  # CJK Unified Ideographs Extension A
    (0x4E00, 0x9FFF),  # CJK Unified Ideographs
    (0xF900, 0xFAFF),  # CJK Compatibility Ideographs
    (0x20000, 0x2A6DF),  # CJK Unified Ideographs Extension B
    (0x2A700, 0x2EBEF),  # CJK Unified Ideographs Extensions C-F
    (0x2F800, 0x2FA1F),  # CJK Compatibility Ideographs Supplement
)

_APOSTROPHE_CONNECTORS = ".'\u2019:"
_DECIMAL_CONNECTORS = ".,"

# One token in ASCII text: word runs joined by apostrophe or decimal connectors.
_ASCII_WORD = re.compile(
    r"\w+(?:(?:(?<=[^\W\d_])[.'\u2019:](?=[^\W\d_])|(?<=\d)[.,](?=\d))\w+)*"
)


def _compact_ranges(codepoints: Iterable[int]) -> tuple[tuple[int, int], ...]:
    """Group ascending code points into inclusive ``(start, end)`` runs."""
    ranges: list[tuple[int, int]] = []
    start = end = -1
    for codepoint in codepoints:
        if codepoint == end + 1:
            end = codepoint
            continue
        if end >= 0:
            ranges.append((start, end))
        start = end = codepoint
    if end >= 0:
        ranges.append((start, end))
    return tuple(ranges)


@cache
def _combining_mark_ranges() -> tuple[tuple[int, int], ...]:
    """Compact BMP code point ranges with Unicode category Mn or Mc."""
    return _compact_ranges(
        codepoint
        for codepoint in range(0x10000)
        if unicodedata.category(chr(codepoint)) in ("Mn", "Mc")
    )


def _class_escape(codepoint: int) -> str:
    """Regex escape for one code point used inside a character class."""
    return f"\\u{codepoint:04x}" if codepoint <= 0xFFFF else f"\\U{codepoint:08x}"


def _class_body(ranges: Iterable[tuple[int, int]]) -> str:
    """Character class body matching every code point in ``ranges``."""
    parts: list[str] = []
    for start, end in ranges:
        parts.append(_class_escape(start))
        if end != start:
            parts.append("-" + _class_escape(end))
    return "".join(parts)


def _char_class(chars: str) -> str:
    """Character class matching exactly the characters of ``chars``."""
    return "[" + "".join(_class_escape(ord(ch)) for ch in chars) + "]"


@cache
def _non_ascii_word() -> re.Pattern[str]:
    """Pattern matching one token in text that is not pure ASCII.

    A CJK character and the marks following it form their own token. Other
    tokens are runs of base characters with their marks; a connector joins
    them when the last base character before it and the base character after
    it are both letters (apostrophe connectors) or both decimal digits (dot
    and comma connectors).
    """
    marks = "[" + _class_body(_combining_mark_ranges()) + "]*"
    cjk = "[" + _class_body(_CJK_RANGES) + "]"
    letter = f"(?!{cjk})[^\\W\\d_]"
    digit = f"(?!{cjk})\\d"
    apostrophe = _char_class(_APOSTROPHE_CONNECTORS)
    decimal = _char_class(_DECIMAL_CONNECTORS)
    group = f"(?:{letter}|{digit}|_){marks}"
    piece = (
        f"(?:{letter}{marks}{apostrophe}(?={letter})"
        f"|{digit}{marks}{decimal}(?={digit})"
        f"|{group})"
    )
    return re.compile(f"(?:{cjk}{marks}|(?:{piece})*{group})")


def tokenize(text: str) -> list[str]:
    """Lower-case ``text`` and split it into Lucene-like keyword tokens.

    Apostrophes, dots, colons and decimal separators join word runs, every Han
    and Hiragana character is its own token, and combining marks stay attached
    to the preceding token instead of splitting or forming a token alone.
    """
    lowered = text.lower()
    pattern = _ASCII_WORD if lowered.isascii() else _non_ascii_word()
    tokens: list[str] = pattern.findall(lowered)
    return tokens


@dataclass(frozen=True)
class QueryTerms:
    """Query words split into row-selecting words, stop words and counts."""

    match: tuple[str, ...]
    stop: tuple[str, ...]
    counts: Mapping[str, int]

    def __bool__(self) -> bool:
        return bool(self.match)


def select_terms(query: str) -> QueryTerms:
    """Split ``query`` into distinct words, capped at the first 128 distinct ones.

    Repeated words keep counting after the cap, later new words are ignored.
    ``match`` holds the non-stop words, or every word when the query holds only
    stop words.  ``stop`` holds the stop words of a query that also has non-stop
    words.  ``counts`` counts every kept word, stop words included.
    """
    counts: dict[str, int] = {}
    for word in tokenize(query):
        if word in counts:
            counts[word] += 1
        elif len(counts) < _MAX_QUERY_TERMS:
            counts[word] = 1
    words = tuple(counts)
    non_stop = tuple(word for word in words if word not in STOP)
    if not non_stop:
        return QueryTerms(match=words, stop=(), counts=MappingProxyType(counts))
    stop = tuple(word for word in words if word in STOP)
    return QueryTerms(match=non_stop, stop=stop, counts=MappingProxyType(counts))


def rounded_length(length: int) -> int:
    """Round a field length to about four significant bits above 24.

    Lengths below 40 stay exact, matching how Lucene's BM25 rounds field lengths.
    """
    if length < 40:
        return length
    excess = length - 24
    shift = excess.bit_length() - 4
    return 24 + ((excess >> shift) << shift)


def _longest_safe_fragment(term: str) -> str:
    """Longest substring of ``term`` free of database-unsafe characters."""
    longest = ""
    fragment_start = 0
    end = len(term)
    for index, ch in enumerate(term):
        unsafe = ch in UNSAFE_CHARS or (
            ch == "i" and index + 1 < end and term[index + 1] == "\u0307"
        )
        if not unsafe:
            continue
        fragment = term[fragment_start:index]
        if len(fragment) > len(longest):
            longest = fragment
        fragment_start = index + 1
    fragment = term[fragment_start:]
    if len(fragment) > len(longest):
        longest = fragment
    return longest


def database_needles(terms: Sequence[str]) -> list[str]:
    """One longest lower-case-safe substring per term, de-duplicated in order."""
    needles: list[str] = []
    seen: set[str] = set()
    for term in terms:
        needle = _longest_safe_fragment(term)
        if needle in seen:
            continue
        seen.add(needle)
        needles.append(needle)
    return needles


_Candidate = tuple[str, tuple[str, ...], list[Counter[str]], list[int]]


def _field_texts(record: tuple[object, ...], field_count: int) -> tuple[str, ...]:
    """Normalized field texts for a record; non-str and missing values are ''."""
    fields: list[str] = []
    for field_index in range(field_count):
        position = field_index + 1
        value = record[position] if position < len(record) else ""
        fields.append(value if isinstance(value, str) else "")
    return tuple(fields)


@dataclass(frozen=True)
class FieldStatistics:
    """Whole-database statistics of one field; frequencies keyed by hash(word)."""

    documents: int
    mean_length: float
    frequencies: Mapping[int, int]


@dataclass(frozen=True)
class LaneStatistics:
    """Whole-database statistics of every field of the lane."""

    fields: tuple[FieldStatistics, ...]

    def frequency(self, field_index: int, term: str) -> int:
        """Rows of the field holding ``term``, or 0 when unknown."""
        if not 0 <= field_index < len(self.fields):
            return 0
        return self.fields[field_index].frequencies.get(hash(term), 0)


class StatisticsBuilder:
    """Counts whole-database field statistics, one page of records at a time."""

    def __init__(self, field_count: int) -> None:
        self._field_count = field_count
        self._documents = [0] * field_count
        self._tokens = [0] * field_count
        self._word_rows: list[Counter[str]] = [Counter() for _ in range(field_count)]

    def add(self, records: Iterable[tuple[object, ...]]) -> None:
        """Count documents, tokens and word rows of ``records``."""
        for record in records:
            fields = _field_texts(record, self._field_count)
            for field_index, text in enumerate(fields):
                tokens = tokenize(text)
                if not tokens:
                    continue
                self._documents[field_index] += 1
                self._tokens[field_index] += len(tokens)
                counter = self._word_rows[field_index]
                for word in set(tokens):
                    counter[word] += 1

    def build(self) -> LaneStatistics:
        """Freeze the counts; only words in two or more rows keep a frequency."""
        fields: list[FieldStatistics] = []
        for field_index in range(self._field_count):
            documents = self._documents[field_index]
            mean_length = self._tokens[field_index] / documents if documents else 0.0
            frequencies: dict[int, int] = {}
            for word, rows in self._word_rows[field_index].items():
                if rows < 2:
                    continue
                key = hash(word)
                frequencies[key] = max(rows, frequencies.get(key, 0))
            fields.append(
                FieldStatistics(
                    documents=documents,
                    mean_length=mean_length,
                    frequencies=MappingProxyType(frequencies),
                )
            )
        return LaneStatistics(fields=tuple(fields))


def _collect_candidates(
    records: Iterable[tuple[object, ...]],
    field_count: int,
    words: set[str],
) -> list[_Candidate]:
    """Records holding at least one of ``words`` in some field."""
    candidates: list[_Candidate] = []
    for record in records:
        fields = _field_texts(record, field_count)
        counters: list[Counter[str]] = []
        lengths: list[int] = []
        for text in fields:
            tokens = tokenize(text)
            counters.append(Counter(tokens))
            lengths.append(len(tokens))
        if not any(words.intersection(counter) for counter in counters):
            continue
        candidates.append((str(record[0]), fields, counters, lengths))
    return candidates


def _candidate_df(
    candidates: Sequence[_Candidate],
    words: Sequence[str],
    field_count: int,
) -> list[dict[str, int]]:
    """Per field, how many candidates hold each query word."""
    counts: list[dict[str, int]] = [{} for _ in range(field_count)]
    for _uuid, _fields, counters, _lengths in candidates:
        for field_index in range(field_count):
            counter = counters[field_index]
            field_counts = counts[field_index]
            for word in words:
                if counter.get(word, 0):
                    field_counts[word] = field_counts.get(word, 0) + 1
    return counts


def _candidate_field_sizes(
    candidates: Sequence[_Candidate],
    field_count: int,
) -> tuple[list[int], list[int]]:
    """Per field: candidates with a non-empty field and their token sum."""
    non_empty = [0] * field_count
    total = [0] * field_count
    for _uuid, _fields, _counters, lengths in candidates:
        for field_index in range(field_count):
            length = lengths[field_index]
            if not length:
                continue
            non_empty[field_index] += 1
            total[field_index] += length
    return non_empty, total


def _length_norm(length: int, mean_length: float) -> float:
    """BM25 length normalization for a field of ``length`` tokens."""
    return _BM25_K1 * (1.0 - _BM25_B + _BM25_B * rounded_length(length) / mean_length)


def _field_scoring(
    terms: QueryTerms,
    candidates: Sequence[_Candidate],
    statistics: LaneStatistics,
) -> tuple[list[float], list[dict[str, float]]]:
    """Per field: mean length and idf of each query word candidates hold."""
    field_count = len(statistics.fields)
    words = tuple(terms.counts)
    candidate_df = _candidate_df(candidates, words, field_count)
    non_empty, total_lengths = _candidate_field_sizes(candidates, field_count)
    means: list[float] = []
    idfs: list[dict[str, float]] = []
    for field_index in range(field_count):
        cached = statistics.fields[field_index]
        df = {
            word: max(statistics.frequency(field_index, word), count)
            for word, count in candidate_df[field_index].items()
        }
        documents = max(
            cached.documents,
            non_empty[field_index],
            max(df.values(), default=0),
        )
        if cached.mean_length > 0:
            mean_length = cached.mean_length
        elif non_empty[field_index]:
            mean_length = total_lengths[field_index] / non_empty[field_index]
        else:
            mean_length = 0.0
        means.append(mean_length)
        idfs.append(
            {
                word: math.log(1.0 + (documents - count + 0.5) / (count + 0.5))
                for word, count in df.items()
            }
        )
    return means, idfs


def _score_candidate(
    candidate: _Candidate,
    terms: QueryTerms,
    means: Sequence[float],
    idfs: Sequence[Mapping[str, float]],
) -> float:
    _uuid, _fields, counters, lengths = candidate
    contributions: list[float] = []
    for field_index, counter in enumerate(counters):
        mean_length = means[field_index]
        if mean_length <= 0:
            continue
        norm = _length_norm(lengths[field_index], mean_length)
        field_idf = idfs[field_index]
        for word, weight in terms.counts.items():
            tf = counter.get(word, 0)
            if not tf:
                continue
            contributions.append(weight * field_idf[word] * tf / (tf + norm))
    return math.fsum(contributions)


def rank(
    terms: QueryTerms,
    records: Iterable[tuple[object, ...]],
    statistics: LaneStatistics,
    limit: int,
    *,
    match_stop_words: bool,
) -> list[tuple[str, float]]:
    """Rank records matching ``terms`` by whole-database BM25 scores.

    A record is a candidate when some field holds a ``match`` word, or a
    ``stop`` word when ``match_stop_words`` is set. Scores use ``statistics``
    plus the candidates themselves, so the database only narrows candidates.
    Ties break by field texts in field order, then uuid ascending.
    """
    if limit <= 0 or not terms:
        return []
    words = set(terms.match)
    if match_stop_words:
        words.update(terms.stop)
    field_count = len(statistics.fields)
    candidates = _collect_candidates(records, field_count, words)
    if not candidates:
        return []
    means, idfs = _field_scoring(terms, candidates, statistics)
    scored = [
        (
            _score_candidate(candidate, terms, means, idfs),
            candidate[1],
            candidate[0],
        )
        for candidate in candidates
    ]
    scored.sort(key=lambda row: (-row[0], row[1], row[2]))
    return [(uuid, score) for score, _fields, uuid in scored[:limit]]
