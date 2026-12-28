"""Self/subject binding and TypedAssertion construction from a proposal.

Part of menhir.services.typed_scalar_rules; re-exported by that facade.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import (
    Any,
    Callable,
)

from menhir.domain.typed_assertion import TypedAssertion
from menhir.domain.relation_said import parse_relation_said
from menhir.services.typed_scalar_rules_semantics import classify_absolute_semantics

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from menhir.services.typed_scalar_rules_proposal import TypedScalarProposal



#: Exact first-person self tokens (C.4.3 canonical-self binding). The extraction PROMPT already
#: normalizes "I"/"me"/"my" to subject="user" (see the extract instruction), so "user" is the common
#: case; the rest are defensive. This is an EXACT allowlist, NEVER a prefix — a possessed object like
#: "my car" (subject="my car") and every NAMED third party fall through to ordinary entity binding and
#: can therefore never bind to self.
#: DOMAIN: scalar-proposal ``subject_text``. Deliberately NARROWER than the extraction-time set in
#: ``graphiti_extraction_policy`` (which adds "my"/"mine"): those are plausible entity NAMES but not
#: plausible SUBJECTS -- a proposal with subject "my" is malformed, and admitting it would bind
#: garbage to the human. Do not "unify" these three sets; they answer different questions over
#: different inputs. See ``domain/self_identity.SELF_ALIASES``.
SELF_TOKENS = frozenset({"user", "the user", "i", "me", "myself"})

#: Canonical display for a self-bound subject. Matches the extraction prompt's subject convention so a
#: materialized View reads naturally ("user's coins: 37"); the authority is the bound self UUID.
SELF_SUBJECT_DISPLAY = "user"

#: A seam that maps a namespace to its ONE canonical self subject: returns (subject_uuid, display) for
#: the namespace's stable self :Entity (ensuring it exists), or None when self-binding is unavailable
#: (e.g. no namespace). Injected so the pure binders stay offline-testable.
ResolveSelfSubject = Callable[["str | None"], "tuple[str, str] | None"]


def _is_self_reference(subject_text: str) -> bool:
    """True when `subject_text` denotes the first-person self (the namespace's canonical user)."""
    return subject_text.strip().lower() in SELF_TOKENS


_POSSESSIVE_LEAD_WORDS = frozenset({"my", "our", "his", "her", "their", "your", "its"})
_ARTICLE_LEAD_WORDS = frozenset({"the", "a", "an", "this", "that"})


def _normalize_phrase(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def _strip_article(text: str) -> str:
    words = _normalize_phrase(text).split(" ")
    if len(words) > 1 and words[0] in _ARTICLE_LEAD_WORDS:
        words = words[1:]
    return " ".join(words)


def counting_subject_echoes_object(
    subject_text: str, *, count_object: str, count_item: str, count_family: str, attribute: str,
) -> bool:
    """True when a counting row's subject is just the counted thing restated ("the museum" for a
    museum visit) rather than a person: the row then belongs to the user. Never true for a blank or
    self-token subject, nor a possessive one ("my sister", "David's baby"). Otherwise true when the
    subject's tokens overlap the row's relation tokens (family, else object, else attribute), or the
    subject minus a leading determiner equals the item minus a leading determiner."""
    from menhir.domain.count_match import family_tokens, relation_tokens

    normalized = _normalize_phrase(subject_text)
    if not normalized or _is_self_reference(normalized):
        return False
    if normalized.split(" ")[0] in _POSSESSIVE_LEAD_WORDS:
        return False
    if "'s" in normalized or "’s" in normalized or "s'" in normalized or "s’" in normalized:
        return False
    row = {
        "count_family": count_family, "count_object": count_object, "attribute": attribute,
    }
    row_tokens = set(relation_tokens(row))
    if row_tokens and row_tokens & set(family_tokens(normalized)):
        return True
    item = _strip_article(count_item)
    return bool(item) and _strip_article(normalized) == item


#: Leading determiners the perceiver sometimes keeps on an extracted subject where the resolved
#: entity does not carry them ("my boots" against an entity named "boots"). Stripped only as a
#: FALLBACK spelling of the query, never on the first attempt, and never enough on its own to make a
#: match non-unique -- see `_bind_subject`.
_SUBJECT_DETERMINERS = ("my ", "your ", "our ", "his ", "her ", "their ", "its ", "the ")
#: The POSSESSIVE subset of `_SUBJECT_DETERMINERS`. Incidental ``new`` is stripped ONLY after one of
#: these ("my new black shoes" -> "black shoes"); the plain article "the" never triggers a ``new``
#: strip ("the new house" keeps "new house"), because "the <new> <name>" is far more often a proper
#: name than a possessed object, and collapsing it risks the same referent-ambiguity the fail-closed
#: binder exists to refuse.
_POSSESSIVE_DETERMINERS = ("my ", "your ", "our ", "his ", "her ", "their ", "its ")


#: A seam that resolves a subject against entities OUTSIDE the current episode — the same-namespace
#: repository — by a bounded list of normalized subject spellings. Injected so the pure binder stays
#: offline-testable. Returns candidate `{uuid, name}` ROWS (the repository already enforces
#: same-namespace/group_id, nonblank uuid, and excludes derived Views); the caller applies the SAME
#: unique fail-closed binder to them. None/absent means the fallback is disabled (local-only binding).
LookupNamespaceEntities = Callable[["str | None", "list[str]"], "list[dict[str, Any]]"]

#: A seam that resolves a subject which is a relation said ("my brother") to the entity an episode
#: in the namespace called by that relation. Injected so the pure binder stays offline-testable.
#: Returns candidate `{uuid, name}` rows; the caller requires EXACTLY ONE (zero or more than one
#: abstains). None/absent means relation binding is disabled.
LookupRelationEntities = Callable[[str, str], "list[dict[str, Any]]"]


def _subject_variants(target: str) -> list[str]:
    """Fallback spellings of an extracted subject, in priority order, excluding `target` itself.

    Two syntactic normalizations only, both of which rewrite HOW the same subject is written rather
    than WHICH subject is meant:
      * drop a leading determiner ("my boots" -> "boots")
      * a CONSTRAINED POSSESSIVE + incidental ``new``: only when a leading POSSESSIVE determiner was
        dropped ("my new black shoes") does a following ``new`` become optional, yielding "new black
        shoes" then "black shoes". The ``new``-keeping spelling is always emitted BEFORE the
        ``new``-stripped one, ``new`` is NEVER stripped from the bare target (an arbitrary name like
        "New York" with no determiner is untouched), and it is NOT stripped after the plain article
        "the new house" (which stays "new house") — the article case is far more often a proper name.
      * treat `_`/`-` as word separators ("shift_schedule" -> "shift schedule"), which is the
        perceiver emitting a slot key where a surface form belongs

    Deliberately NOT stemming, synonyms, or substring matching: those change the referent and would
    reintroduce exactly the ambiguity the fail-closed rule exists to refuse."""
    seen: list[str] = []

    def _add(candidate: str) -> None:
        candidate = candidate.strip()
        if candidate and candidate != target and candidate not in seen:
            seen.append(candidate)

    stripped = target
    for determiner in _SUBJECT_DETERMINERS:
        if target.startswith(determiner):
            stripped = target[len(determiner):].strip()
            _add(stripped)
            # Constrained possessive + incidental "new": only after a POSSESSIVE determiner was
            # dropped, so "the new house" keeps "new house" and a bare "New York" is untouched.
            if determiner in _POSSESSIVE_DETERMINERS and stripped.startswith("new "):
                _add(stripped[len("new "):])
            break
    for base in (target, stripped):
        if "_" in base or "-" in base:
            _add(base.replace("_", " ").replace("-", " "))
    return seen


def _subject_spellings(subject_text: str) -> list[str]:
    """The bounded, priority-ordered list of NORMALIZED spellings used for an exact repository lookup:
    the target itself first, then its syntactic variants, deduplicated. No fuzzy/substring/stem/
    synonyms — every spelling is an exact normalized name form, and the binder still requires a unique
    match."""
    target = subject_text.strip().lower()
    if not target:
        return []
    out = [target]
    for variant in _subject_variants(target):
        if variant not in out:
            out.append(variant)
    return out


class _SubjectMatchStatus(Enum):
    ABSENT = "absent"
    AMBIGUOUS = "ambiguous"
    INVALID = "invalid"
    UNIQUE = "unique"


@dataclass(frozen=True)
class _SubjectMatch:
    status: _SubjectMatchStatus
    uuid: str | None = None
    display: str | None = None


def _match_from_candidates(
    subject_text: str, candidates: list[dict[str, Any]],
) -> _SubjectMatch:
    """Bind the first matching spelling, preserving why binding must abstain.

    Only an absent spelling permits a less-specific variant or repository fallback. An ambiguous
    or invalid match is a refusal, not permission to select another owner.
    """
    target = subject_text.strip().lower()
    if not target:
        return _SubjectMatch(_SubjectMatchStatus.ABSENT)

    def _match(candidate: str) -> _SubjectMatch:
        matches = [
            e for e in candidates
            if str(e.get("name", "") or "").strip().lower() == candidate
        ]
        if not matches:
            return _SubjectMatch(_SubjectMatchStatus.ABSENT)
        if len(matches) != 1:
            return _SubjectMatch(_SubjectMatchStatus.AMBIGUOUS)
        uuid = str(matches[0].get("uuid") or "").strip()
        if not uuid:
            return _SubjectMatch(_SubjectMatchStatus.INVALID)
        return _SubjectMatch(
            _SubjectMatchStatus.UNIQUE,
            uuid,
            str(matches[0].get("name") or "").strip() or subject_text,
        )

    exact = _match(target)
    if exact.status is not _SubjectMatchStatus.ABSENT:
        return exact

    for variant in _subject_variants(target):
        if variant in SELF_TOKENS:
            continue
        match = _match(variant)
        if match.status is not _SubjectMatchStatus.ABSENT:
            return match
    return _SubjectMatch(_SubjectMatchStatus.ABSENT)


def _bind_from_candidates(
    subject_text: str, candidates: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    """Keep the tuple-shaped binder for local callers while refusing non-unique owners."""
    match = _match_from_candidates(subject_text, candidates)
    if match.status is _SubjectMatchStatus.UNIQUE:
        return match.uuid, match.display
    return None, None


def _bind_subject(
    subject_text: str, entities: list[dict[str, Any]],
) -> tuple[str | None, str | None]:
    """Bind `subject_text` to a UNIQUE surviving entity by exact normalized-name equality. Returns
    (subject_uuid, subject_display) on a single match; (None, None) on zero OR multiple (abstain from
    authority) OR a match whose uuid is blank. Deliberately NOT fuzzy: asserting authority on an
    ambiguous or approximate identity is precisely what the fail-closed binding rule forbids.

    The exact spelling is tried FIRST and always wins, so this is behaviour-preserving for every
    subject that already bound. Only when it matches nothing do syntactic variants
    (`_subject_variants`) get a turn, and each variant must ITSELF produce exactly one match --
    ambiguity in a fallback abstains just as it does in the primary. A variant that resolves to a
    first-person token is refused outright: self binds through the canonical-self seam and MUST NOT
    be reachable by lexical name-match, or a per-episode `user` node could become the self subject."""
    return _bind_from_candidates(subject_text, entities)


def _resolve_subject(
    subject_text: str, entities: list[dict[str, Any]], namespace: str | None,
    resolve_self_subject: ResolveSelfSubject | None,
    lookup_namespace_entities: LookupNamespaceEntities | None = None,
    *,
    lookup_relation_entities: LookupRelationEntities | None = None,
    self_echo: bool = False,
) -> tuple[str | None, str | None]:
    """Resolve a subject to (subject_uuid, subject_display), preferring the canonical self identity.

    `self_echo` (a counting row whose subject merely restates the counted thing, see
    `counting_subject_echoes_object`) routes through the self seam BEFORE any entity-name matching and
    fails closed to (None, None) when the seam yields nothing.

    Ordering is deliberately conservative and additive:
      1. CANONICAL SELF first: a first-person subject binds to the namespace's ONE stable self entity
         via the injected `resolve_self_subject` seam — never to a per-episode node and never through
         lexical name-match, so replay is idempotent and no `I`/`user` entity is ever minted per
         episode. Named third parties never reach this branch (SELF_TOKENS is an exact allowlist).
      2. EXACT LOCAL EPISODE matching next: bind against the episode's SURVIVING linked entities by
         exact normalized-name equality (`_bind_from_candidates`). Authority is asserted ONLY on a
         unique local match.
      3. OPTIONAL same-namespace repository lookup, ONLY when the local pass has no match: when
         `lookup_namespace_entities` is supplied AND `namespace` is nonblank, ask the repository for
         same-namespace entities matching the bounded normalized spellings, then feed those rows
         through the SAME unique fail-closed binder. A local ambiguous or invalid match abstains
         without consulting another owner. If the repository lookup RAISES, binding abstains to
         (None, None) immediately: an unknown answer is not an absent one, so the relation step
         never runs. No fuzzy/substring/stem/synonyms anywhere.
      4. OPTIONAL relation-said lookup LAST, ONLY when the local pass was ABSENT AND the namespace
         pass neither matched UNIQUE nor abstained AMBIGUOUS/INVALID (a raising namespace lookup
         abstains instead of reaching here): when `lookup_relation_entities` is supplied AND
         `namespace` is nonblank AND the subject parses as a relation said ("my brother"), ask the
         repository for the entities an episode called by that relation. The rows are counted
         BEFORE any uuid is read, so a blank-uuid row still counts: binding requires EXACTLY ONE
         row in total AND a nonblank uuid on it (display = its name); zero rows, more than one
         row, or a blank uuid abstains. A local exact-name match always wins over this step; a
         namespace-lookup ambiguity or invalid match abstains without consulting it. Self subjects
         never reach it (step 1 handles first person).

    When the self seam is absent, unavailable, or the subject is not first-person, and none of the
    local, namespace, or relation passes yields a unique match, binding abstains to (None, None) —
    the caller records an advisory, never an unverified owner."""
    if self_echo:
        if resolve_self_subject is None:
            return None, None
        bound = resolve_self_subject(namespace)
        if bound is not None and bound[0]:
            return bound
        return None, None
    if resolve_self_subject is not None and _is_self_reference(subject_text):
        bound = resolve_self_subject(namespace)
        if bound is not None and bound[0]:
            return bound
        # CF-131: the seam was CONSULTED for a real namespace and failed (ensure_self_entity
        # raised and was swallowed). Refuse the lexical fallback -- self binds through the
        # canonical seam or not at all.
        #
        # Scoped to `namespace` truthiness on purpose, because that is exactly the condition
        # under which the fallback is dangerous. `_make_self_seam` returns None in two shapes:
        #
        #   ns is blank    -> it declines WITHOUT touching the adapter. ensure_self_entity never
        #                     runs, so _absorb_self_entity_forks never runs for that namespace,
        #                     so a per-episode `user` node is NOT doomed. Legacy lexical binding
        #                     stays, which is what test_resolve_falls_through_when_no_seam and
        #                     the coordinator tests pin.
        #   ns is present  -> the MERGE was attempted and failed. The self machinery IS live here,
        #                     so the next successful ensure_self_entity runs
        #                     _absorb_self_entity_forks, which ends in DETACH DELETE and orphans
        #                     any assertion bound to the twin onto a dead uuid. Refuse.
        if namespace:
            return None, None
    local = _match_from_candidates(subject_text, entities)
    if local.status is _SubjectMatchStatus.UNIQUE:
        return local.uuid, local.display
    if local.status is not _SubjectMatchStatus.ABSENT:
        return None, None
    namespace_status = _SubjectMatchStatus.ABSENT
    if lookup_namespace_entities is not None and namespace:
        try:
            rows = lookup_namespace_entities(namespace, _subject_spellings(subject_text))
        except Exception:  # noqa: BLE001 - the repository fallback is best-effort; never crash binding
            # Unknown is not absent: refuse here so the relation step cannot bind on it.
            return None, None
        namespace_match = _match_from_candidates(subject_text, rows or [])
        if namespace_match.status is _SubjectMatchStatus.UNIQUE:
            return namespace_match.uuid, namespace_match.display
        namespace_status = namespace_match.status
    # Step 4: relation said ("my brother"). Only when the namespace pass neither matched UNIQUE nor
    # abstained AMBIGUOUS/INVALID, the seam is present, the namespace is nonblank, and the subject
    # parses as a relation. Exactly one row binds; zero or more than one abstains.
    if (
        lookup_relation_entities is not None
        and namespace
        and namespace_status is _SubjectMatchStatus.ABSENT
    ):
        role = parse_relation_said(subject_text)
        if role is not None:
            try:
                relation_rows = lookup_relation_entities(namespace, role)
            except Exception:  # noqa: BLE001 - best-effort; never crash binding
                relation_rows = []
            # Count every row before reading any uuid: a blank row still occupies the count.
            rows_total = list(relation_rows or [])
            if len(rows_total) == 1:
                uuid = str(rows_total[0].get("uuid") or "").strip()
                if uuid:
                    display = str(rows_total[0].get("name") or "").strip() or subject_text
                    return uuid, display
    return None, None


def _assertion_from_proposal(
    p: TypedScalarProposal, *, subject_uuid: str, subject_display: str, valid_at: str,
    learned_at: str, time_basis: str, evidence_tier: str, namespace: str | None,
    perceiver_version: str, name_embedding: "list[float] | None" = None,
    embed_version: str | None = None,
) -> TypedAssertion:
    """Build the durable `TypedAssertion` from a committed proposal + its resolved (or sentinel)
    subject. The proposal's span/ordinal/episode flow through unchanged, so the assertion's
    binding-stable `source_key` is IDENTICAL to the one the proposal predicted (shared
    `build_source_key`) — the whole point of C.4.1's identity contract."""
    return TypedAssertion(
        subject_uuid=subject_uuid, subject_display=subject_display,
        attribute=p.attribute, scope=p.scope, value_kind=p.value_kind, unit=p.unit,
        operation=p.operation, value=p.value, stated_span=p.stated_span,
        episode_uuid=p.episode_uuid, valid_at=valid_at, learned_at=learned_at,
        span_start=p.span_start, span_end=p.span_end, claim_ordinal=p.claim_ordinal,
        time_basis=time_basis, evidence_tier=evidence_tier,
        perceiver_version=perceiver_version, namespace=namespace,
        # deterministic, span-local correction classification (NOT an LLM field; out of identity keys)
        absolute_semantics=classify_absolute_semantics(p.stated_span, p.operation),
        name_embedding=name_embedding, embed_version=embed_version,
        importance=p.importance,
        count_object=p.count_object, count_item=p.count_item, count_action=p.count_action,
    )
