"""Classify a raw RELATES_TO relation name into a typed relation kind and role.

Pure and deterministic: no LLM, no graph, no I/O. A relation edge carries a raw
``name`` (the RELATES_TO name, stored in upper-snake verb phrases such as
``FATHER_OF``, ``WORKS_AT``, ``MOVED_TO_PACKAGE``). This module maps the whole
normalized name onto one of a small closed set of *kinds* and records which
endpoint HOLDS the role relative to the other.

Because production edge names are a long tail of mostly code/project relations
(``USES``, ``HAS_FILE``, ``OWNS_TOKEN_COUNT_POLICY``, ``MANAGES_TABLE``), matching
is WHOLE-name only (never substring or keyword), and most kinds require the holder
side to be a known ``person`` (or, for ``owns``, a ``person`` or ``organization``).
An unknown endpoint kind (types off at ingest) still classifies the symmetric
social kinds — family, partner, friend, coworker — and ``manager_of``.

``holder`` is ``"source"`` or ``"target"``: the endpoint that holds the role or
kind relative to the other endpoint. For ``Sam FATHER_OF Lily`` the source (Sam)
holds ``family:father``; for ``Lily HAS_FATHER Sam`` the target (Sam) holds it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

#: The endpoint of a RELATES_TO edge that holds the role: its source or its target.
Holder = Literal["source", "target"]

#: Family role vocabulary, reusing ``relation_said``'s list plus the generic
#: ``parent``/``child``/``sibling``. Synonyms are folded to canonical roles.
_FAMILY_SYNONYMS: dict[str, str] = {
    "mom": "mother",
    "dad": "father",
    "grandma": "grandmother",
    "grandpa": "grandfather",
}

#: Canonical family roles (already normalized to ``_`` and folded away from synonyms).
_FAMILY_ROLES: frozenset[str] = frozenset({
    "mother", "father", "parent", "brother", "sister", "sibling", "son", "daughter",
    "child", "grandmother", "grandfather", "aunt", "uncle", "cousin", "niece", "nephew",
    "stepmother", "stepfather", "stepbrother", "stepsister",
    "mother_in_law", "father_in_law", "brother_in_law", "sister_in_law",
})

#: Partner role words (the word itself is the role).
_PARTNER_ROLES: frozenset[str] = frozenset({
    "married_to", "wife_of", "husband_of", "spouse_of", "partner_of",
    "girlfriend_of", "boyfriend_of", "fiance_of", "fiancee_of", "dating",
})
_PARTNER_WORDS: frozenset[str] = frozenset({
    "wife", "husband", "spouse", "partner", "girlfriend", "boyfriend", "fiance", "fiancee",
})

#: Bare role words that map to the friend kind.
_FRIEND_WORDS: frozenset[str] = frozenset({"friend", "best_friend"})

#: Bare role words that map to the coworker kind.
_COWORKER_WORDS: frozenset[str] = frozenset({"coworker", "colleague", "teammate"})

#: Bare role words that map to the manager_of kind (the word names the manager).
_MANAGER_WORDS: frozenset[str] = frozenset({"boss", "manager"})


def _normalize(raw_name: str) -> str:
    """Casefold, ``-``/space -> ``_``, collapse repeated ``_``, strip a leading ``is_``."""
    lowered = str(raw_name or "").casefold()
    collapsed = re.sub(r"[^a-z0-9]+", "_", lowered).strip("_")
    collapsed = re.sub(r"_+", "_", collapsed)
    if collapsed.startswith("is_"):
        collapsed = collapsed[3:]
    return collapsed


def _is_person(kind: str | None) -> bool:
    """True when ``kind`` is ``None`` (unknown) or the known kind ``person``.

    Used for the *symmetric social* kinds (family/partner/friend/coworker/manager_of),
    which classify whenever both endpoints are person-or-unknown.
    """
    return kind is None or kind == "person"


def _is_known_person(kind: str | None) -> bool:
    """True only when ``kind`` is exactly ``person`` (an unknown ``None`` is *not* a holder).

    Used for the *directed* kinds (``works_at``/``lives_in``/``member_of``) whose holder
    side must be a known person: an unknown endpoint kind cannot hold the role.
    """
    return kind == "person"


@dataclass(frozen=True)
class RelationClass:
    """One classified relation: its ``kind``, optional ``role`` and holding endpoint."""

    kind: str
    role: str | None
    holder: Holder


def classify_relation(
    raw_name: str, *, source_kind: str | None, target_kind: str | None
) -> RelationClass | None:
    """Classify one RELATES_TO name into a relation kind, or ``None`` when unclassified.

    ``source_kind``/``target_kind`` are the endpoint ``entity_kind`` values (lowercase
    kind or ``None`` when unknown). Matching is on the WHOLE normalized name.
    """
    name = _normalize(raw_name)
    if not name:
        return None
    return _classify(name, source_kind=source_kind, target_kind=target_kind)


def _family(
    name: str, source_kind: str | None, target_kind: str | None
) -> RelationClass | None:
    # Both endpoints may be any kind except a known non-person kind.
    if not (_is_person(source_kind) and _is_person(target_kind)):
        return None
    role: str
    holder: Holder
    # Exception table first (holder semantics differ from the ``<role>_of`` default).
    if name == "child_of":
        return RelationClass("family", "child", "source")
    if name == "parent_of":
        return RelationClass("family", "parent", "source")
    if name == "has_child":
        return RelationClass("family", "child", "target")
    if name == "has_parent":
        return RelationClass("family", "parent", "target")
    if name.startswith("has_"):
        role = name[len("has_"):]
        holder = "target"
    elif name.endswith("_of"):
        role = name[: -len("_of")]
        holder = "source"
    else:
        role = name
        holder = "source"
    role = _FAMILY_SYNONYMS.get(role, role)
    # ``child_organization_of`` is explicitly NOT family; ``*_in_law`` is normalized to ``_``.
    if role == "child_organization":
        return None
    if role not in _FAMILY_ROLES:
        return None
    return RelationClass("family", role, holder)


def _partner(
    name: str, source_kind: str | None, target_kind: str | None
) -> RelationClass | None:
    if not (_is_person(source_kind) and _is_person(target_kind)):
        return None
    # ``business_partner_of`` is a coworker relation, not a partner one (check first).
    if name == "business_partner_of":
        return RelationClass("coworker", None, "source")
    if name in ("has_wife", "has_husband", "has_partner", "has_spouse"):
        return RelationClass("partner", name[len("has_"):], "target")
    if name in _PARTNER_ROLES:
        role = name[: -len("_of")] if name.endswith("_of") else name
        if name == "fiancee_of":
            role = "fiance"
        # ``married_to``/``dating`` are symmetric; the source is the holder by convention.
        return RelationClass("partner", role, "source")
    return None


def _friend(
    name: str, source_kind: str | None, target_kind: str | None
) -> RelationClass | None:
    if not (_is_person(source_kind) and _is_person(target_kind)):
        return None
    if name == "has_friend":
        return RelationClass("friend", None, "target")
    if name in ("friend_of", "friends_with", "best_friend_of"):
        return RelationClass("friend", None, "source")
    return None


def _coworker(
    name: str, source_kind: str | None, target_kind: str | None
) -> RelationClass | None:
    if not (_is_person(source_kind) and _is_person(target_kind)):
        return None
    if name in ("works_with", "coworker_of", "colleague_of", "teammate_of",
                "business_partner_of"):
        return RelationClass("coworker", None, "source")
    return None


def _manager_of(
    name: str, source_kind: str | None, target_kind: str | None
) -> RelationClass | None:
    if not (_is_person(source_kind) and _is_person(target_kind)):
        return None
    if name in ("manages", "manager_of", "supervises", "boss_of"):
        return RelationClass("manager_of", None, "source")
    # ``is_managed_by`` normalizes (after the ``is_`` strip) to ``managed_by``.
    if name in ("managed_by", "reports_to"):
        return RelationClass("manager_of", None, "target")
    return None


def _works_at(
    name: str, source_kind: str | None, target_kind: str | None
) -> RelationClass | None:
    # The holder side must be a KNOWN person; the other side is organization/place/project/None.
    if _is_known_person(source_kind) and target_kind in (None, "organization", "place", "project"):
        if name in ("works_at", "works_for", "works_in", "employed_by", "employee_of"):
            return RelationClass("works_at", None, "source")
    if source_kind in (None, "organization", "place", "project") and _is_known_person(target_kind):
        if name == "employs":
            return RelationClass("works_at", None, "target")
    return None


def _lives_in(
    name: str, source_kind: str | None, target_kind: str | None
) -> RelationClass | None:
    if _is_known_person(source_kind) and target_kind in (None, "place"):
        if name in ("lives_in", "lives_at", "resides_in", "resides_at"):
            return RelationClass("lives_in", None, "source")
        if name == "moved_to" and source_kind == "person" and target_kind == "place":
            return RelationClass("lives_in", None, "source")
    return None


def _member_of(
    name: str, source_kind: str | None, target_kind: str | None
) -> RelationClass | None:
    if _is_known_person(source_kind) and target_kind in (None, "organization", "project"):
        if name in ("member_of", "plays_for"):
            return RelationClass("member_of", None, "source")
        if name == "belongs_to" and source_kind == "person":
            return RelationClass("member_of", None, "source")
        if name == "joined" and target_kind == "organization":
            return RelationClass("member_of", None, "source")
    if source_kind in (None, "organization", "project") and _is_known_person(target_kind):
        if name == "has_member":
            return RelationClass("member_of", None, "target")
    return None


#: Kinds that may hold an ``owns`` relation (OWNS is common between code entities).
_OWNER_KINDS = ("person", "organization")


def _owns(
    name: str, source_kind: str | None, target_kind: str | None
) -> RelationClass | None:
    if name in ("owns", "owned") and source_kind in _OWNER_KINDS:
        return RelationClass("owns", None, "source")
    if name in ("owned_by", "is_owned_by") and target_kind in _OWNER_KINDS:
        return RelationClass("owns", None, "target")
    return None


def _classify(
    name: str, *, source_kind: str | None, target_kind: str | None
) -> RelationClass | None:
    # ``works_on`` is the person-project relation, not ``works_at``: mapped to ``other`` (None).
    if name == "works_on":
        return None
    # Family / partner / friend / coworker / manager_of are symmetric-social: they classify
    # whenever both endpoints are person-or-unknown.
    for table in (_family, _partner, _friend, _coworker, _manager_of):
        found = table(name, source_kind, target_kind)
        if found is not None:
            return found
    # The remaining kinds require a known holder side.
    for table in (_works_at, _lives_in, _member_of, _owns):
        found = table(name, source_kind, target_kind)
        if found is not None:
            return found
    return None


def classify_role_word(role: str) -> RelationClass | None:
    """Classify a bare mention role word (``"brother"``, ``"wife"``, ``"boss"``) to a kind.

    Unlike :func:`classify_relation`, this maps a *role word* — the canonical value produced
    by :mod:`menhir.domain.relation_said` — onto the family/partner/friend/coworker/manager_of
    tables. The holder is always ``"source"`` (the mentioned owner holds the role). An unknown
    role word returns ``None``. Never matches non-social kinds (``works_at`` etc.).
    """
    word = _normalize(role)
    if not word:
        return None
    word = _FAMILY_SYNONYMS.get(word, word)
    if word in _FAMILY_ROLES:
        return RelationClass("family", word, "source")
    if word in _PARTNER_WORDS:
        canonical = "fiance" if word == "fiancee" else word
        return RelationClass("partner", canonical, "source")
    if word in _FRIEND_WORDS:
        return RelationClass("friend", None, "source")
    if word in _COWORKER_WORDS:
        return RelationClass("coworker", None, "source")
    if word in _MANAGER_WORDS:
        return RelationClass("manager_of", None, "source")
    return None


# ``classify_relation`` returns ``RelationClass``, exposed by name for callers.
__all__ = ["Holder", "RelationClass", "classify_relation", "classify_role_word"]
