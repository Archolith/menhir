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


def _normalize(text: str) -> str:
    """Strip, casefold, collapse whitespace, and normalize ``-`` to a space (word separator)."""
    collapsed = " ".join(str(text or "").casefold().split())
    return collapsed.replace("-", " ")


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


def _owner_pattern() -> str:
    """Regex alternation of the normalized owners, longest first so "the user's" wins."""
    owners = sorted(_OWNER_SET, key=len, reverse=True)
    return "|".join(re.escape(owner) for owner in owners)


def _role_pattern() -> str:
    """Regex alternation of the normalized role spellings, longest first so "best friend" wins."""
    spellings = sorted(_ROLE_LOOKUP, key=len, reverse=True)
    return "|".join(re.escape(spelling) for spelling in spellings)


#: ``<owner> <role>`` at word boundaries, over the normalized text.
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
    """
    normalized = _normalize(text)
    if not normalized:
        return frozenset()
    return frozenset(
        _ROLE_LOOKUP[match.group("role")]
        for match in _RELATION_RE.finditer(normalized)
    )


__all__ = ["find_relations", "parse_relation_said"]
