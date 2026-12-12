"""Menhir extraction instruction builders (relation completeness, self-binding, repair).

Part of menhir.infrastructure.graphiti_extraction_policy; re-exported by that facade.
"""

from __future__ import annotations

import re
from typing import Any

from menhir.domain.self_identity import (
    InferredSubjectEndpointEnvelope,
    SelfSubjectEndpointEnvelope,
    is_self_alias,
)
from menhir.infrastructure.graphiti_extraction_policy_core import (
    CombinedExtractionReceipt,
)


# ---------------------------------------------------------------------------
# Menhir extraction instructions
# ---------------------------------------------------------------------------


#: Subject-neutral half of the relation-completeness contract.
_RELATION_COMPLETENESS_CORE = """\
MENHIR RELATION COMPLETENESS:
- Do not return an entity without a relationship when CURRENT MESSAGES state what the subject
  does, owns, uses, prefers, plans, experiences, believes, or explicitly wants to learn about
  that entity.
- Do not invent a relationship merely to connect an entity. If the current text truly states no
  relationship, omit the entity as well.
"""

#: First-person half. Appended ONLY when the episode text actually contains a first-person
#: reference (`_is_first_person`).
_FIRST_PERSON_SELF_BINDING = """\
- In a human-authored first-person statement, represent I/me/my with the canonical entity `user`
  and emit the direct speaker-to-target relationship. Include `user` in extracted_entities.
- Example: "I'm actually using a new app I recently downloaded." must include entities `user`
  and `new app`, plus `user` -> `USES` -> `new app` with a self-contained fact.
- Explicit first-person informational intent is relationship-bearing. For example, "I'd like to
  know more about X", "I'm looking to learn more about X", or "I'm interested in understanding X"
  must emit `user` -> `WANTS_TO_KNOW_MORE_ABOUT` or `INTERESTED_IN` -> `X`.
- Apply that rule only when CURRENT MESSAGES explicitly state the speaker's informational intent.
  A bare request or question such as "Can you tell me about X?" does not by itself assert durable
  interest in X.
"""


def _first_person_self_binding(marker: str | None) -> str:
    """The first-person rules, bound to `user` or to an opaque endpoint marker."""
    if marker is None:
        return _FIRST_PERSON_SELF_BINDING
    return f"""\
- In a human-authored first-person statement, represent I/me/my with the exact opaque entity
  `{marker}` and emit the direct speaker-to-target relationship. Include
  `{marker}` in extracted_entities.
- Explicit first-person informational intent is relationship-bearing. Emit
  `{marker}` -> `WANTS_TO_KNOW_MORE_ABOUT` or `INTERESTED_IN` -> the target.
- Apply that rule only when CURRENT MESSAGES explicitly state the speaker's informational intent.
  A bare request or question such as "Can you tell me about X?" does not by itself assert durable
  interest in X.
"""


_DO_NOT_INVENT = "- Do not invent a relationship"


def _relation_completeness_instructions(
    endpoint: SelfSubjectEndpointEnvelope | None,
    episode_text: str,
) -> str:
    """Render the relation-completeness contract for one episode."""
    if not _is_first_person(episode_text):
        # NOTHING for third-person text -- not even the subject-neutral core.
        return ""
    core = _RELATION_COMPLETENESS_CORE
    marker = endpoint.marker if endpoint is not None else None
    head, sep, tail = core.partition(_DO_NOT_INVENT)
    return head + _first_person_self_binding(marker) + sep + tail


_RELATIONLESS_REPAIR_CORE = """\
CORRECTIVE RE-EXTRACTION:
Your previous extraction returned one or more entities but no usable relationship, so every entity
would be orphan-pruned and the memory would be lost. Re-read CURRENT MESSAGES and return a complete
entity-and-edge extraction. Do not invent facts. If the text truly contains no relationship, return
both lists empty.
"""

_REPAIR_FIRST_PERSON_USER = (
    'Pay special attention to first-person predicates such as "I use...", "I own...", '
    '"I prefer...", "I plan...", "I\'d like to know more about X", and "I\'m interested in '
    'understanding X"; bind a human first-person speaker to `user`. Explicit informational '
    "intent must emit `WANTS_TO_KNOW_MORE_ABOUT` or `INTERESTED_IN`. A bare request or "
    'question such as "Can you tell me about X?" does not by itself assert durable interest. '
)


def _relationless_repair_instructions(
    endpoint: SelfSubjectEndpointEnvelope | None,
    episode_text: str,
) -> str:
    """Repair-pass instructions, with the first-person rules gated the same way."""
    if not _is_first_person(episode_text):
        return _RELATIONLESS_REPAIR_CORE
    if endpoint is None:
        first_person = _REPAIR_FIRST_PERSON_USER
    else:
        first_person = (
            'For first-person predicates such as "I use...", "I own...", "I prefer...", or '
            f'"I plan...", bind the current human speaker to the exact opaque entity `{endpoint.marker}`. '
            "Explicit informational intent must emit `WANTS_TO_KNOW_MORE_ABOUT` or `INTERESTED_IN`. "
            "A bare request or question does not by itself assert durable interest. "
        )
    head, sep, tail = _RELATIONLESS_REPAIR_CORE.partition("Do not invent facts.")
    return head + first_person + sep + tail


def _subject_endpoint_correction_instructions(
    endpoint: SelfSubjectEndpointEnvelope,
) -> str:
    return f"""\
MENHIR INVALID AUTHOR-ENDPOINT CORRECTION:
- Your previous extraction used a self-like entity without the declared current-author endpoint.
- Discard that extraction and re-extract CURRENT MESSAGES.
- For every relationship whose subject or object is I/me/my or the current message's author, use
  the exact opaque entity name `{endpoint.marker}` as that endpoint.
- Do not emit `user`, `I`, `me`, or `my` as a substitute for the current author.
- Keep third-person users, roles, customers, and quoted or reported speakers distinct.
"""


# A refusal hint, NOT proof of authorship or subjecthood.
_AUTHOR_REFERENCE_RE = re.compile(r"\b(?:i|me|my|mine|myself)\b", re.IGNORECASE)


def _is_first_person(text: str) -> bool:
    """True when `text` contains a first-person singular reference."""
    return bool(_AUTHOR_REFERENCE_RE.search(text or ""))


# Sentence or line boundaries: an unterminated line counts as its own (non-question) sentence.
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\n+")


_BARE_NAME_STRIP = ".,;:!?'\"`‘’‚‛“”„‟"


_BARE_NAME_MAX_WORDS = 8
# Auxiliary/linking verbs mean a clause, not a name; a false reject keeps the visible relationless failure.
_BARE_NAME_VERB_TOKENS = frozenset({
    "is", "are", "was", "were", "am", "be", "been", "being", "has", "have", "had", "do", "does",
    "did", "will", "would", "can", "could", "should", "shall", "may", "might", "must",
})
_BARE_NAME_QUOTES = "\'\"`‘’‚‛“”„‟"


def _normalize_bare_name(text: str) -> str:
    return " ".join((text or "").casefold().split()).strip(_BARE_NAME_STRIP + " ")


def _is_bare_name_mention(entity_name: str, episode_text: str) -> bool:
    """True when the whole non-first-person turn is just `entity_name` (normalized).

    A name has no sentence punctuation (`. ! ? ;` or a newline; comma and colon are allowed), no
    auxiliary/linking verb, and at most `_BARE_NAME_MAX_WORDS` words, so a sentence echoed as one
    entity is not a bare name.
    """
    if _is_first_person(episode_text):
        return False
    norm = _normalize_bare_name(episode_text)
    if not norm or norm != _normalize_bare_name(entity_name):
        return False
    tokens = norm.split()
    if len(tokens) > _BARE_NAME_MAX_WORDS or any(t in _BARE_NAME_VERB_TOKENS for t in tokens):
        return False
    inner = (episode_text or "").strip().strip(_BARE_NAME_QUOTES + " \t\r\n")
    return not any(ch in inner for ch in ".!?;\n")


def _is_claimless_question(text: str) -> bool:
    """True when every sentence of `text` is a question and none refers to the author."""
    body = (text or "").strip()
    if not body or _is_first_person(body):
        return False
    sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(body) if s.strip()]
    return bool(sentences) and all(s.endswith("?") for s in sentences)


def _unresolved_author_aliases(
    nodes: list[Any], receipt: CombinedExtractionReceipt,
) -> set[str]:
    if receipt.self_subject_endpoint is None:
        return set()
    names = [str(getattr(node, "name", "") or "") for node in nodes]
    if (receipt.self_subject_endpoint.marker not in names
            and not _is_first_person(receipt.episode_text)):
        return set()  # Ordinary third-person/RBAC-only `user` is not the author.
    return {
        str(getattr(node, "uuid", "") or "") for node in nodes
        if is_self_alias(getattr(node, "name", None))
    }


def _subject_endpoint_instructions(
    endpoint: SelfSubjectEndpointEnvelope | None,
) -> str | None:
    if endpoint is None:
        return None
    return f"""\
MENHIR STRUCTURAL CURRENT-MESSAGE AUTHOR ENDPOINT:
- The exact opaque entity name `{endpoint.marker}` denotes the author of CURRENT MESSAGES only.
- Use `{endpoint.marker}` as the endpoint for every relation asserted by I/me/my or the current
  message's author. Do not substitute a generic speaker label.
- Do not use the marker for a person speaking inside quoted or reported speech.
- Do not replace third-person users, customers, roles, tables, collections, or application actors
  with the marker.
- Preserve source-qualified names such as `application user`; a bare `user` in mixed author text
  is ambiguous. Omit an uncertain attribution rather than inventing a substitute author entity.
- Preserve negation. Questions, hypothetical statements, and other speakers' claims are not
  affirmative facts about the author. Relation interpretation is inference, not owner confirmation.
- Sarcasm and irony are not affirmative facts. When the message itself contradicts the literal
  claim (`oh sure, I'm a brilliant gardener, every plant I own is dead`), store the meant
  sense or only the literal events, never the ironic claim.
- Emit `{endpoint.marker}` only when at least one extracted edge about the current author uses it.
"""

def _inferred_endpoint_instructions(
    endpoint: InferredSubjectEndpointEnvelope | None,
    turn_role: str,
) -> str | None:
    if endpoint is None:
        return None
    marker = endpoint.marker
    writer_is_human = (
        f"- CURRENT MESSAGES are written by that human, so the writer's I/me/my also denote "
        f"`{marker}`.\n"
        if turn_role == "user"
        else "- The writer's own I/me/my (an assistant, agent, or tool) is NOT the human user.\n"
    )
    return f"""\
MENHIR STRUCTURAL USER ENDPOINT:
- The exact opaque entity name `{marker}` denotes the human user whom the writer of CURRENT
  MESSAGES works for or assists (often written "the user" or "User").
- Use `{marker}` as the endpoint for every relation about that human. Do not substitute `user`,
  `the user`, or another label for it.
{writer_is_human}- Do not use `{marker}` for application users, customers, accounts, roles, permissions,
  database tables, collections, or for anyone speaking inside quoted or reported speech.
- Preserve negation. Questions and hypothetical statements are not facts about the human user.
- Sarcasm and irony are not affirmative facts. When the message itself contradicts the literal
  claim (`oh sure, I'm a brilliant gardener, every plant I own is dead`), store the meant
  sense or only the literal events, never the ironic claim.
- Emit `{marker}` only when at least one extracted edge about the human user uses it.
"""


def _first_person_endpoint(receipt: CombinedExtractionReceipt) -> Any:
    """Envelope whose marker the first-person rules bind to, or None for the plain `user` rules."""
    if receipt.self_subject_endpoint is not None:
        return receipt.self_subject_endpoint
    if receipt.inferred_subject_endpoint is not None and receipt.turn_role == "user":
        return receipt.inferred_subject_endpoint
    return None


_RELATIONLESS_REPAIR_CONTEXT_INSTRUCTIONS = """\
ADJACENT TRANSCRIPT CONTEXT:
PREVIOUS MESSAGES are context, not current claims. Use them only to resolve what a pronoun,
shorthand reply, bare choice, or bare number in CURRENT MESSAGES refers to. If the current speaker
selects a value offered in PREVIOUS MESSAGES, that selection is a current claim; recover its subject
and unit from the context. Emit relationships only for claims or choices made in CURRENT MESSAGES.
Do not extract a claim merely because it appears in PREVIOUS MESSAGES.
"""

_RELATIONLESS_REPAIR_CONTEXT_MAX_CHARS = 6000


def _combine_extraction_instructions(*parts: str | None) -> str:
    """Append Menhir instructions without discarding a caller's custom extraction contract."""
    return "\n\n".join(part.strip() for part in parts if isinstance(part, str) and part.strip())
