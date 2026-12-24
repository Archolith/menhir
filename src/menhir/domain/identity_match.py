"""Pure identity-match scorer: how strongly an extracted name/summary matches a candidate.

Pure and deterministic: no LLM, no graph, no I/O. The scorer compares one extracted mention
(name plus summary) against one candidate entity (name, mention surfaces, summary) and returns a
``MatchResult`` with an integer score, a band, and the reason codes that produced it. Three
independent parts add up:

* the name class (relation phrase, exact, alias, near, none) against the candidate name and its
  surface names;
* the relation outcome (unknown, agree, conflict, mismatch) between the roles said on each side;
* a context bonus when the two summaries share enough content tokens.

At ingest the extracted node has no summary yet (Graphiti writes it after resolution), so the
context bonus never applies there and the extracted side has a role only when its name says one
("my brother"). A near name alone therefore always scores low.

Levenshtein distance is implemented locally so the module stays dependency-free.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from menhir.domain.relation_said import find_relations, parse_relation_said, role_named

#: Bands, from strongest to weakest.
BAND_HIGH = "high"
BAND_MEDIUM = "medium"
BAND_LOW = "low"

#: Name classes, in precedence order.
NAME_RELATION_PHRASE = "name_relation_phrase"
NAME_EXACT = "name_exact"
NAME_ALIAS = "name_alias"
NAME_NEAR = "name_near"
NAME_NONE = "name_none"

#: Relation outcomes.
RELATION_UNKNOWN = "relation_unknown"
RELATION_AGREE = "relation_agree"
RELATION_CONFLICT = "relation_conflict"
RELATION_MISMATCH = "relation_mismatch"

#: Context bonus.
CONTEXT_OVERLAP = "context_overlap"

#: Set by the caller (not the scorer) when the candidate's evidence could not be read.
EVIDENCE_UNAVAILABLE = "evidence_unavailable"

#: Points per name class.
_NAME_POINTS = {
    NAME_RELATION_PHRASE: 0,
    NAME_EXACT: 3,
    NAME_ALIAS: 2,
    NAME_NEAR: 1,
    NAME_NONE: 0,
}

#: Points per relation outcome.
_RELATION_POINTS = {
    RELATION_UNKNOWN: 0,
    RELATION_AGREE: 2,
    RELATION_CONFLICT: 0,
    RELATION_MISMATCH: -1,
}

#: Generic role -> the specific roles it covers. A pair agrees when one side is the generic of
#: the other.
_GENERIC_ROLES: dict[str, frozenset[str]] = {
    "sibling": frozenset({"brother", "sister"}),
    "parent": frozenset({"mother", "father"}),
    "child": frozenset({"son", "daughter"}),
    "spouse": frozenset({"wife", "husband"}),
    "partner": frozenset({"wife", "husband", "spouse", "girlfriend", "boyfriend", "fiance"}),
}

#: Family roles (as spelled in ``relation_said``'s role table) plus the partner set and the
#: generic sibling/parent/child/spouse roles. Two of these on opposite sides conflict.
_KIN_ROLES: frozenset[str] = frozenset({
    "mother", "father", "parent", "brother", "sister", "sibling", "son", "daughter", "child",
    "wife", "husband", "spouse", "partner", "girlfriend", "boyfriend", "fiance",
    "grandmother", "grandfather", "aunt", "uncle", "cousin", "niece", "nephew",
    "stepmother", "stepfather", "stepbrother", "stepsister",
    "mother-in-law", "father-in-law", "brother-in-law", "sister-in-law",
})

#: Small fixed stopword list for the summary token overlap.
_STOPWORDS: frozenset[str] = frozenset({
    "the", "and", "for", "with", "that", "this", "these", "those", "from", "into", "about",
    "have", "has", "had", "was", "were", "are", "his", "her", "hers", "him", "she", "they",
    "them", "their", "you", "your", "yours", "our", "ours", "but", "not", "all", "any", "can",
    "who", "whom", "what", "when", "where", "which", "while", "also", "been", "being", "does",
    "did", "doing", "there", "here", "then", "than", "some", "such", "very", "just", "over",
    "under", "more", "most", "much", "many", "own", "same", "other", "another", "each", "both",
    "user", "users", "said", "says", "say", "one", "two", "out", "off", "per", "via",
})

#: Minimum Jaccard similarity of the two summaries' content tokens for the context bonus.
_CONTEXT_THRESHOLD = 0.2

#: Shortest normalized name eligible for the near class.
_NEAR_MIN_LEN = 3
#: Shorter-name length at or below which a distance of 1 is still "near".
_NEAR_SHORT_LEN = 7

#: Name classes that say the two names are one spelling. Two mentions in the same memory are one
#: person only on one of these; a shared role or an overlapping summary alone is not enough.
_SAME_NAME_CLASSES: tuple[str, ...] = (NAME_EXACT, NAME_ALIAS, NAME_NEAR)


@dataclass(frozen=True)
class MatchResult:
    """Outcome of one identity match: total score, band, and the reason codes behind it."""

    score: int
    band: str
    reasons: tuple[str, ...]


def _normalize_name(text: str) -> str:
    """Casefold, drop everything that is not a letter/digit/space, and collapse whitespace."""
    kept = "".join(
        char for char in str(text or "").casefold() if char.isalnum() or char.isspace()
    )
    return " ".join(kept.split())


def _levenshtein(left: str, right: str) -> int:
    """Edit distance between ``left`` and ``right`` (insert, delete, substitute cost 1)."""
    if left == right:
        return 0
    if not left:
        return len(right)
    if not right:
        return len(left)
    previous = list(range(len(right) + 1))
    for i, left_char in enumerate(left, start=1):
        current = [i]
        for j, right_char in enumerate(right, start=1):
            current.append(min(
                previous[j] + 1,
                current[j - 1] + 1,
                previous[j - 1] + (left_char != right_char),
            ))
        previous = current
    return previous[-1]


def _is_alias(left: str, right: str) -> bool:
    """True when one name's token set is a proper non-empty subset of the other's."""
    left_tokens = frozenset(left.split())
    right_tokens = frozenset(right.split())
    if not left_tokens or not right_tokens:
        return False
    return left_tokens < right_tokens or right_tokens < left_tokens


def _is_near(left: str, right: str) -> bool:
    """True when both names are long enough and within the allowed edit distance."""
    shorter = min(len(left), len(right))
    if shorter < _NEAR_MIN_LEN:
        return False
    limit = 1 if shorter <= _NEAR_SHORT_LEN else 2
    return _levenshtein(left, right) <= limit


def _name_class(extracted_name: str, candidate_names: Sequence[str]) -> str:
    """First name class (in precedence order) that any candidate name satisfies."""
    if parse_relation_said(extracted_name) is not None:
        return NAME_RELATION_PHRASE
    extracted = _normalize_name(extracted_name)
    normalized = [_normalize_name(name) for name in candidate_names]
    if extracted and any(extracted == name for name in normalized):
        return NAME_EXACT
    if any(_is_alias(extracted, name) for name in normalized):
        return NAME_ALIAS
    if any(_is_near(extracted, name) for name in normalized):
        return NAME_NEAR
    return NAME_NONE


def roles_agree(left: str, right: str) -> bool:
    """True when the two roles are equal or one is the generic of the other."""
    if left == right:
        return True
    return right in _GENERIC_ROLES.get(left, frozenset()) or left in _GENERIC_ROLES.get(
        right, frozenset()
    )


def _relation_class(extracted_roles: frozenset[str], candidate_roles: frozenset[str]) -> str:
    """Relation outcome between the two role sets."""
    if not extracted_roles or not candidate_roles:
        return RELATION_UNKNOWN
    if any(roles_agree(left, right) for left in extracted_roles for right in candidate_roles):
        return RELATION_AGREE
    if any(
        left in _KIN_ROLES and right in _KIN_ROLES
        for left in extracted_roles
        for right in candidate_roles
    ):
        return RELATION_CONFLICT
    return RELATION_MISMATCH


def _content_tokens(text: str) -> frozenset[str]:
    """Content tokens of a summary: normalized words of length >= 3 that are not stopwords."""
    return frozenset(
        token for token in _normalize_name(text).split()
        if len(token) >= 3 and token not in _STOPWORDS
    )


def _context_overlaps(extracted_summary: str, candidate_summary: str) -> bool:
    """True when the Jaccard similarity of the two summaries' content tokens reaches 0.2."""
    left = _content_tokens(extracted_summary)
    right = _content_tokens(candidate_summary)
    if not left or not right:
        return False
    return len(left & right) / len(left | right) >= _CONTEXT_THRESHOLD


def _band(total: int, relation_class: str) -> str:
    """Band for a total score; a relation conflict always forces the low band."""
    if relation_class == RELATION_CONFLICT:
        return BAND_LOW
    if total >= 3:
        return BAND_HIGH
    if total == 2:
        return BAND_MEDIUM
    return BAND_LOW


def score_identity_match(
    *,
    extracted_name: str,
    extracted_summary: str,
    candidate_name: str,
    candidate_surfaces: Sequence[tuple[str, str | None]],
    candidate_summary: str,
) -> MatchResult:
    """Score how strongly an extracted mention matches one candidate entity.

    ``candidate_surfaces`` are ``(name, role)`` pairs: the names join the candidate name in the
    name comparison, the non-None roles join the candidate's summary relations. The score is the
    name points plus the relation points plus the context bonus; the reasons tuple lists the name
    code, the relation code, then ``context_overlap`` when present.
    """
    candidate_names = [candidate_name, *(name for name, _role in candidate_surfaces)]
    name_class = _name_class(extracted_name, candidate_names)

    extracted_roles = set(find_relations(extracted_summary))
    said_role = parse_relation_said(extracted_name)
    if said_role is not None:
        extracted_roles.add(said_role)
    candidate_roles = set(find_relations(candidate_summary))
    candidate_said_role = parse_relation_said(candidate_name)
    if candidate_said_role is not None:
        candidate_roles.add(candidate_said_role)
    candidate_roles.update(
        role for _name, role in candidate_surfaces if role is not None
    )
    relation_class = _relation_class(frozenset(extracted_roles), frozenset(candidate_roles))

    reasons = [name_class, relation_class]
    total = _NAME_POINTS[name_class] + _RELATION_POINTS[relation_class]
    if _context_overlaps(extracted_summary, candidate_summary):
        reasons.append(CONTEXT_OVERLAP)
        total += 1

    return MatchResult(score=total, band=_band(total, relation_class), reasons=tuple(reasons))


def _digit_runs(text: str) -> tuple[str, ...]:
    """Digit runs of the normalized name, in order ("Student 12b" -> ("12",))."""
    runs: list[str] = []
    run = ""
    for char in _normalize_name(text):
        if char.isdigit():
            run += char
        elif run:
            runs.append(run)
            run = ""
    if run:
        runs.append(run)
    return tuple(runs)


def _numbered_labels_differ(left_name: str, right_name: str) -> bool:
    """True when both names carry digits and their digit runs are not the same.

    Two numbered labels ("Student 1", "Student 2") are one character apart, so the near class
    would otherwise pair them; the digits say they are two labels, not spellings of one name.
    """
    left_runs = _digit_runs(left_name)
    right_runs = _digit_runs(right_name)
    return bool(left_runs) and bool(right_runs) and left_runs != right_runs


def same_memory_match(
    *,
    left_name: str,
    left_summary: str,
    right_name: str,
    right_summary: str,
) -> MatchResult | None:
    """Score two mentions from one memory, only when their names say they are one spelling.

    ``left`` is scored as the extracted side and ``right`` as the candidate, with no surfaces. The
    result is returned only when the name class is exact, alias or near: a shared role or an
    overlapping summary says the two were mentioned together, not that they are one person (people
    listed together often share a role, as in "my brothers Sam and Joel"). Two numbered names whose
    digit runs differ ("Student 1" / "Student 2") are labels rather than one spelling and also
    return None.
    """
    result = score_identity_match(
        extracted_name=left_name,
        extracted_summary=left_summary,
        candidate_name=right_name,
        candidate_surfaces=(),
        candidate_summary=right_summary,
    )
    if _name_class(left_name, (right_name,)) not in _SAME_NAME_CLASSES:
        return None
    if _numbered_labels_differ(left_name, right_name):
        return None
    return result


def has_match_evidence(
    *,
    extracted_name: str,
    candidate_name: str,
    candidate_surfaces: Sequence[tuple[str, str | None]],
    result: MatchResult,
) -> bool:
    """True when something positive suggests the pair is one person: a similar name or same role.

    Decides only whether a merge may be suggested. It never changes the score or the band, so a
    bare role ("mom" and "mother") can earn a suggestion here without ever linking a mention.
    """
    if RELATION_AGREE in result.reasons:
        return True
    names = [candidate_name, *(name for name, _role in candidate_surfaces)]
    if _name_class(extracted_name, names) in (NAME_EXACT, NAME_ALIAS, NAME_NEAR):
        return True
    said = role_named(extracted_name)
    if said is None:
        return False
    roles = {role_named(name) for name in names} | {role for _name, role in candidate_surfaces}
    return any(role is not None and roles_agree(said, role) for role in roles)


__all__ = [
    "BAND_HIGH",
    "BAND_LOW",
    "BAND_MEDIUM",
    "CONTEXT_OVERLAP",
    "EVIDENCE_UNAVAILABLE",
    "NAME_ALIAS",
    "NAME_EXACT",
    "NAME_NEAR",
    "NAME_NONE",
    "NAME_RELATION_PHRASE",
    "RELATION_AGREE",
    "RELATION_CONFLICT",
    "RELATION_MISMATCH",
    "RELATION_UNKNOWN",
    "MatchResult",
    "has_match_evidence",
    "roles_agree",
    "same_memory_match",
    "score_identity_match",
]
