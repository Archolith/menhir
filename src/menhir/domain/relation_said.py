"""Parse a relation said by an owner ("my brother") into a canonical role.

Pure and deterministic: no LLM, no graph, no I/O. An episode that calls an entity "my brother"
records the relation on the mention surface so a later typed claim whose subject is "my brother"
can bind to that entity. Only an exact ``<owner> <role>`` shape over a fixed vocabulary matches;
anything else (extra words, an unknown role, a third party such as "his brother" or "Sam") is
None. No fuzzy matching.
"""

from __future__ import annotations

import re

#: Owners that introduce a first-person relation. "the user's" / "user's" cover the extraction
#: prompt's convention of writing the speaker as "the user".
_OWNERS = ("my", "our", "the user's", "user's")

#: Fixed role vocabulary. Roles are one or two words; ``-`` is a separator (see ``_normalize``),
#: so the hyphenated entries are matched as their space-separated form after normalization.
_ROLES = (
    "mother", "mom", "father", "dad", "parent", "brother", "sister", "sibling", "son",
    "daughter", "child", "wife", "husband", "spouse", "partner", "girlfriend", "boyfriend",
    "fiance", "fiancee", "grandmother", "grandma", "grandfather", "grandpa", "aunt", "uncle",
    "cousin", "niece", "nephew", "stepmother", "stepfather", "stepbrother", "stepsister",
    "mother-in-law", "father-in-law", "brother-in-law", "sister-in-law", "friend",
    "best friend", "roommate", "neighbor", "neighbour", "boss", "manager", "coworker",
    "co-worker", "colleague", "teammate", "doctor", "dentist", "therapist", "landlord",
    "teacher", "coach", "mentor",
)

#: Synonyms map to one canonical role value.
_SYNONYMS = {
    "mom": "mother",
    "dad": "father",
    "grandma": "grandmother",
    "grandpa": "grandfather",
    "co-worker": "coworker",
    "neighbour": "neighbor",
    "fiancee": "fiance",
}


# Fold hyphen-minus, hyphen and non-breaking hyphen before collapsing whitespace.
# En and em dashes remain appositive punctuation.
_ROLE_PUNCTUATION = str.maketrans("-\u2010\u2011\u2019", "   '")


def _normalize(text: str) -> str:
    """Casefold, normalize hyphens and apostrophes, and collapse whitespace."""
    folded = str(text or "").casefold().translate(_ROLE_PUNCTUATION)
    return " ".join(folded.split())


#: Normalized (post ``_normalize``) role spelling -> canonical role value.
_ROLE_LOOKUP: dict[str, str] = {
    _normalize(role): _SYNONYMS.get(role, role) for role in _ROLES
}
#: Normalized owners.
_OWNER_SET = frozenset(_normalize(owner) for owner in _OWNERS)


def parse_relation_said(text: str) -> str | None:
    """Return the canonical role of an exact ``<owner> <role>`` relation, or None.

    ``text`` is normalized (strip, casefold, collapse whitespace, ``-`` -> space) and a trailing
    ``'s`` is stripped before matching. Exactly two spellings match: ``<owner> <role>`` where the
    owner is one of ``my``, ``our``, ``the user's``, ``user's`` and the role (one or two words) is
    in the fixed vocabulary. Anything else returns None.
    """
    normalized = _normalize(text)
    if normalized.endswith("'s"):
        normalized = normalized[:-2].strip()
    if not normalized:
        return None
    for owner in _OWNER_SET:
        prefix = owner + " "
        if not normalized.startswith(prefix):
            continue
        candidate = normalized[len(prefix):].strip()
        return _ROLE_LOOKUP.get(candidate)
    return None


def role_named(text: str) -> str | None:
    """Return the canonical role a name states, with or without an owner ("my mom", "Mom").

    A bare role does not say whose relation it is, so it is weaker than ``parse_relation_said``:
    use it to suggest that two entities may be the same, never to link them.
    """
    return parse_relation_said(text) or _ROLE_LOOKUP.get(_normalize(text))


def _owner_pattern() -> str:
    """Regex alternation of the normalized owners, longest first so "the user's" wins."""
    owners = sorted(_OWNER_SET, key=len, reverse=True)
    return "|".join(re.escape(owner) for owner in owners)


def _role_pattern() -> str:
    """Regex alternation of the normalized role spellings, longest first so "best friend" wins."""
    spellings = sorted(_ROLE_LOOKUP, key=len, reverse=True)
    return "|".join(re.escape(spelling) for spelling in spellings)


#: ``<owner> <role>`` at word boundaries, over the normalized text. The role alternation is
#: ordered longest first, so the longest role spelling at a position is captured; a possessive
#: right after that capture is rejected by ``find_relations``, never by a lookahead that would
#: let the alternation backtrack to a shorter role (a possessive role names someone else).
_RELATION_RE = re.compile(
    rf"(?<!\w)(?:{_owner_pattern()})\s+(?P<role>{_role_pattern()})(?!\w)"
)


def find_relations(text: str) -> frozenset[str]:
    """Return every canonical role mentioned as ``<owner> <role>`` anywhere in ``text``.

    ``text`` is normalized the same way as in ``parse_relation_said`` (strip, casefold, collapse
    whitespace, ``-`` -> space) and every ``<owner> <role>`` occurrence at word boundaries is
    collected, so "my mom and my boss" yields both roles. Owners are the same fixed set
    (``my``, ``our``, ``the user's``, ``user's``); a third-party owner such as "his brother" or a
    spelling glued to other letters ("mybrother") matches nothing. Roles are returned canonical.
    The longest role spelling at a position is captured first and the match is then dropped when
    the following text is a possessive marker, because a possessive role names someone else:
    "my brother-in-law's wife" does not yield the brother, and "my father-in-law's neighbor" does
    not yield the father.
    """
    normalized = _normalize(text)
    if not normalized:
        return frozenset()
    roles: set[str] = set()
    for match in _RELATION_RE.finditer(normalized):
        if _POSSESSIVE_RE.match(normalized[match.end() : match.end() + 2]) is not None:
            continue
        roles.add(_ROLE_LOOKUP[match.group("role")])
    return frozenset(roles)


#: A role spelling at a word boundary, longest first so "best friend" wins over "friend".
_ROLE_RE = re.compile(rf"(?<!\w)(?P<role>{_role_pattern()})(?!\w)")

#: An owner followed by a role spelling, at word boundaries, over the normalized text.
_OWNER_ROLE_RE = re.compile(
    rf"(?<!\w)(?:{_owner_pattern()})\s+(?P<role>{_role_pattern()})(?!\w)"
)

#: Separators that introduce an appositive after a name: comma or an opening parenthesis. A dash
#: opener is detected on the raw text (see ``_appositive_role``) because ``_normalize`` turns
#: ``-`` into a space.
_APPOSITIVE_OPENERS = (", ", "(")

#: Dash spellings that introduce an appositive, matched on the casefolded raw text.
_DASH_OPENERS = (" - ", " \u2013 ", " \u2014 ")

#: A possessive marker right after a role: ``'s``, ``\u2019s`` or a plural ``s'``.
_POSSESSIVE_RE = re.compile(r"^(?:'s|\u2019s|s')")

#: What may follow a role when the role must end the phrase: end of text, punctuation, or ``and``.
_PHRASE_END_RE = re.compile(r"^(?:[.,;)]| and |$)")

#: Words that continue a phrase after a role instead of naming a person ("my brother at acme").
_PHRASE_CONTINUATIONS = frozenset({
    "and", "at", "in", "on", "of", "to", "for", "with", "from", "by", "who", "which", "that",
    "is", "was", "the", "a", "an",
})

def _role_after_owner(tail: str) -> str | None:
    """Canonical role when ``tail`` starts with ``<owner> <role>``, else None."""
    for owner in _OWNER_SET:
        prefix = owner + " "
        if not tail.startswith(prefix):
            continue
        match = _ROLE_RE.match(tail[len(prefix):].strip())
        if match is not None:
            return _ROLE_LOOKUP[match.group("role")]
    return None


def _role_ending_phrase(tail: str) -> str | None:
    """Canonical role when ``tail`` is ``<owner> <role>`` and the role ends the phrase.

    The role must be followed by end of text, ``.``, ``,``, ``;``, ``)`` or `` and ``; a role
    followed by a possessive marker (``'s``, ``\u2019s``, ``s'``) is never accepted, and neither is
    a role followed by `` and `` that names a second relation ("my brother and my boss").
    """
    for owner in _OWNER_SET:
        prefix = owner + " "
        if not tail.startswith(prefix):
            continue
        rest = tail[len(prefix):].strip()
        match = _ROLE_RE.match(rest)
        if match is None:
            continue
        after = rest[match.end():]
        if _POSSESSIVE_RE.match(after) is not None:
            continue
        if _PHRASE_END_RE.match(after) is None:
            continue
        if after.startswith(" and ") and _RELATION_RE.search(after) is not None:
            continue
        return _ROLE_LOOKUP[match.group("role")]
    return None


def _appositive_role(normalized: str, raw: str) -> str | None:
    """A role that follows an appositive separator (``", "``, ``"("`` or a dash).

    ``raw`` is the casefolded text before normalization, used to spot a dash opener: ``_normalize``
    turns ``-`` into a space, so a dash cannot be told from a word separator afterwards. The dash
    must be a real separator in the raw text, so prose such as "sam met the user's brother at work"
    is not mistaken for an appositive.
    """
    for opener in _APPOSITIVE_OPENERS:
        index = normalized.find(opener)
        if index < 0:
            continue
        tail = normalized[index + len(opener):].strip()
        if opener == "(" and ")" in tail:
            tail = tail[: tail.index(")")].strip()
        role = _role_ending_phrase(tail)
        if role is not None:
            return role
    for opener in _DASH_OPENERS:
        index = raw.find(opener)
        if index < 0:
            continue
        role = _role_ending_phrase(_normalize(raw[index + len(opener):]))
        if role is not None:
            return role
    return None


def _has_copula(normalized: str) -> bool:
    """True when the text contains a copula (" is " / " was ") introducing the relation."""
    return any(copula in normalized for copula in (" is ", " was "))


def _copula_role(normalized: str) -> str | None:
    """A role introduced by a copula after the owners (``"is my brother"``, ``"was ... "``).

    The clause ends at a comma or a period, and a clause naming a second relation ("and my boss")
    yields nothing: the text is not a single noun phrase.
    """
    for copula in (" is ", " was "):
        index = normalized.find(copula)
        if index < 0:
            continue
        tail = normalized[index + len(copula):].strip()
        for stop in (",", "."):
            if stop in tail:
                tail = tail[: tail.index(stop)].strip()
        if len(_RELATION_RE.findall(tail)) != 1:
            continue
        role = _role_ending_phrase(tail)
        if role is not None:
            return role
    return None


def _prefix_role(normalized: str) -> str | None:
    """A role right after the owner prefix, followed by further name words ("my brother sam").

    The prefix form keeps its old shape: the role is followed by at least one more word, and that
    word must not continue the phrase with a preposition or a conjunction ("my brother at acme",
    "my brother and my boss"), so prose is not read as a name. A role followed by a possessive
    marker is never accepted.
    """
    for owner in _OWNER_SET:
        prefix = owner + " "
        if not normalized.startswith(prefix):
            continue
        rest = normalized[len(prefix):].strip()
        match = _ROLE_RE.match(rest)
        if match is None:
            continue
        after = rest[match.end():]
        if _POSSESSIVE_RE.match(after) is not None:
            continue
        words = after.split()
        if not words or words[0] in _PHRASE_CONTINUATIONS:
            continue
        return _ROLE_LOOKUP[match.group("role")]
    return None


def relations_in_noun_phrase(text: str) -> frozenset[str]:
    """Return canonical roles when ``text`` is a noun phrase naming a ``<owner> <role>`` relation.

    Accepts four shapes over the normalized text, using the same owners and role vocabulary as
    ``parse_relation_said``: the whole text ("my brother"); a prefix before a name ("my brother
    sam"); an appositive ("sam, my brother", "sam - my brother", "sam (my brother)"); and a copula
    ("sam is my brother", "sam is the user's brother"). Each accepted shape yields exactly one
    canonical role. In the whole, appositive and copula shapes the role must end the phrase (end of
    text, ``.``, ``,``, ``;``, ``)`` or `` and ``); a role followed by a possessive marker is never
    accepted. A bare third-party owner ("his brother", "sam's wife") yields nothing. No fuzzy
    matching.
    """
    normalized = _normalize(text)
    if not normalized:
        return frozenset()
    raw = " ".join(str(text or "").casefold().split())
    role = _role_ending_phrase(normalized)
    if role is None:
        role = _appositive_role(normalized, raw)
    if role is None and not _has_copula(normalized):
        role = _prefix_role(normalized)
    if role is None:
        role = _copula_role(normalized)
    return frozenset({role}) if role is not None else frozenset()


def _sentence_starts(raw: str) -> list[str]:
    """The raw text split into sentences, each stripped of leading whitespace."""
    return [part.strip() for part in re.split(r"[.!?;]", raw) if part.strip()]


def copula_role_for(subject: str, text: str) -> str | None:
    """Return the role when a sentence of ``text`` reads ``<subject> is|was <owner> <role>``.

    ``subject`` is compared case-insensitively after the same normalization as the rest of the
    module, and must start a sentence of ``text``. The role must end the phrase and is never
    accepted when followed by a possessive marker. A sentence naming a different subject ("the
    user's brother is sam") or prose that merely mentions a relation yields None.
    """
    subject_normalized = _normalize(subject)
    if not subject_normalized:
        return None
    raw = " ".join(str(text or "").casefold().split())
    for sentence in _sentence_starts(raw):
        normalized = _normalize(sentence)
        for copula in (" is ", " was "):
            prefix = subject_normalized + copula
            if not normalized.startswith(prefix):
                continue
            role = _role_ending_phrase(normalized[len(prefix):].strip())
            if role is not None:
                return role
    return None


__all__ = [
    "copula_role_for",
    "find_relations",
    "parse_relation_said",
    "relations_in_noun_phrase",
    "role_named",
]
