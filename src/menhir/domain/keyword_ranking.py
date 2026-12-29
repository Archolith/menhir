"""Keyword tokenization, term selection, database prefiltering and BM25 ranking.

Pure lexical helpers for the keyword lane: Python tokenizes and ranks, while the
database only narrows candidates with a case-insensitive substring filter.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter
from functools import cache
from typing import Iterable, Sequence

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


def select_terms(query: str) -> list[str]:
    """Return the terms to search for and to score.

    Terms are distinct, in query order, capped at 128 distinct query terms before
    stop words are dropped. Stop words are removed unless the query holds only
    stop words, in which case every term is kept.
    """
    query_terms: list[str] = []
    seen: set[str] = set()
    for term in tokenize(query):
        if term in seen:
            continue
        seen.add(term)
        query_terms.append(term)
        if len(query_terms) == _MAX_QUERY_TERMS:
            break
    terms = [term for term in query_terms if term not in STOP]
    return terms or query_terms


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


def _collect_candidates(
    records: Sequence[tuple[object, ...]],
    field_count: int,
    terms: set[str],
) -> list[_Candidate]:
    """Records holding at least one search term in some field."""
    candidates: list[_Candidate] = []
    for record in records:
        fields = _field_texts(record, field_count)
        tokens = [tokenize(field) for field in fields]
        if not any(terms.intersection(field_tokens) for field_tokens in tokens):
            continue
        candidates.append(
            (
                str(record[0]),
                fields,
                [Counter(field_tokens) for field_tokens in tokens],
                [len(field_tokens) for field_tokens in tokens],
            )
        )
    return candidates


def _document_frequencies(
    candidates: Sequence[_Candidate],
    terms: Sequence[str],
) -> dict[tuple[int, str], int]:
    """Number of candidates whose field holds each query term."""
    counts: dict[tuple[int, str], int] = {}
    for _uuid, _fields, counters, _lengths in candidates:
        for field_index, counter in enumerate(counters):
            for term in terms:
                if not counter.get(term, 0):
                    continue
                key = (field_index, term)
                counts[key] = counts.get(key, 0) + 1
    return counts


def _bm25_length_norm(length: int, mean_length: float) -> float:
    ratio = length / mean_length if mean_length > 0 else 0.0
    return _BM25_K1 * (1.0 - _BM25_B + _BM25_B * ratio)


def _score_candidate(
    candidate: _Candidate,
    terms: Sequence[str],
    mean_lengths: Sequence[float],
    idf: dict[tuple[int, str], float],
) -> float:
    _uuid, _fields, counters, lengths = candidate
    contributions: list[float] = []
    for field_index, counter in enumerate(counters):
        norm = _bm25_length_norm(lengths[field_index], mean_lengths[field_index])
        for term in terms:
            tf = counter.get(term, 0)
            if not tf:
                continue
            contributions.append(idf[(field_index, term)] * tf / (tf + norm))
    return math.fsum(contributions)


def rank(
    terms: Sequence[str],
    records: Sequence[tuple[object, ...]],
    total: int,
    mean_lengths: Sequence[float],
    limit: int,
) -> list[tuple[str, float]]:
    """Rank candidates by BM25 over fields and ``terms``.

    ``terms`` (from ``select_terms``) both select the candidates and score them.
    Tie-breaks are field texts ascending in field order, then uuid ascending.
    """
    if limit <= 0:
        return []
    field_count = len(mean_lengths)
    terms = list(dict.fromkeys(terms))
    candidates = _collect_candidates(records, field_count, set(terms))
    if not candidates:
        return []
    n_docs = max(total, len(candidates))
    document_frequencies = _document_frequencies(candidates, terms)
    idf = {
        key: math.log(1.0 + (n_docs - count + 0.5) / (count + 0.5))
        for key, count in document_frequencies.items()
    }
    scored: list[tuple[float, tuple[str, ...], str]] = [
        (
            _score_candidate(candidate, terms, mean_lengths, idf),
            candidate[1],
            candidate[0],
        )
        for candidate in candidates
    ]
    scored.sort(key=lambda row: (-row[0], row[1], row[2]))
    return [(uuid, score) for score, _fields, uuid in scored[:limit]]
