"""Endpoint synthesizability, subject-marker guards, and combined entity/edge sanitization.

Part of menhir.infrastructure.graphiti_extraction_policy; re-exported by that facade.
"""

from __future__ import annotations

import re
from typing import Any

from menhir.domain.self_identity import (
    INFERRED_ENDPOINT_MARKER_PREFIX,
    SUBJECT_ENDPOINT_MARKER_PREFIX,
)
from menhir.infrastructure.self_binding import SelfBindMode
from menhir.infrastructure.graphiti_extraction_policy_core import (
    CombinedExtractionReceipt,
    _SELF_THIRD_PERSON,
    _SELF_FIRST_PERSON,
)


def _normalize_endpoint_name(name: Any) -> str:
    """Match graphiti's exact node-name normalization so endpoint checks agree with resolution."""
    from graphiti_core.utils.maintenance.dedup_helpers import _normalize_string_exact

    return _normalize_string_exact(str(name))


def _active_subject_marker(receipt: CombinedExtractionReceipt | None) -> str:
    endpoint = receipt.self_subject_endpoint if receipt is not None else None
    return endpoint.marker if endpoint is not None else ""


def _is_reserved_subject_marker(value: Any) -> bool:
    return str(value or "").casefold().startswith(
        SUBJECT_ENDPOINT_MARKER_PREFIX.casefold()
    )


def _subject_marker_guard_active(receipt: CombinedExtractionReceipt | None) -> bool:
    return receipt is not None and receipt.self_bind_mode is SelfBindMode.ENFORCE


def _active_inferred_marker(receipt: CombinedExtractionReceipt | None) -> str:
    endpoint = receipt.inferred_subject_endpoint if receipt is not None else None
    return endpoint.marker if endpoint is not None else ""


def _is_reserved_inferred_marker(value: Any) -> bool:
    return str(value or "").casefold().startswith(INFERRED_ENDPOINT_MARKER_PREFIX.casefold())


def _inferred_marker_guard_active(receipt: CombinedExtractionReceipt | None) -> bool:
    return receipt is not None and receipt.inferred_bind_mode is SelfBindMode.ENFORCE


def _inferred_marker_rejects_edge(norm: dict[str, Any], marker: str) -> bool:
    """True when an edge carries inferred-marker transport that is not the active, used marker."""
    prefix = INFERRED_ENDPOINT_MARKER_PREFIX.casefold()
    endpoints = (norm["source_entity_name"], norm["target_entity_name"])
    if any(_is_reserved_inferred_marker(e) and e != marker for e in endpoints):
        return True
    text = " ".join(norm[key] for key in ("relation_type", "fact"))
    if prefix not in text.casefold():
        return False
    if not marker or marker not in endpoints:
        return True
    remainder = re.sub(re.escape(marker), "", text, flags=re.IGNORECASE)
    return prefix in remainder.casefold()


# Pronoun / role-label endpoints that must never be synthesized as KG identities.
_NON_SYNTHESIZABLE_ENDPOINTS = frozenset(
    {
        "i", "me", "my", "mine", "myself",
        "we", "us", "our", "ours", "ourselves",
        "you", "your", "yours", "yourself", "yourselves",
        "he", "him", "his", "himself",
        "she", "her", "hers", "herself",
        "it", "its", "itself",
        "they", "them", "their", "theirs", "themselves",
        "this", "that", "these", "those",
        "who", "whom", "whose", "which", "what",
        "user", "the user", "assistant", "the assistant", "system",
        "someone", "somebody", "anyone", "anybody",
        "everyone", "everybody", "no one", "nobody", "none",
    }
)


#: Canonical self-entity display name. Mirrors `menhir.services.typed_scalar_rules
#: .SELF_SUBJECT_DISPLAY` deliberately by value rather than by import: infrastructure must not
#: depend on services.



def _receipt_turn_role(receipt: "CombinedExtractionReceipt | None") -> str:
    """Structured turn role carried on the receipt, else 'unknown'."""
    role = getattr(receipt, "turn_role", None) if receipt is not None else None
    return role if isinstance(role, str) else "unknown"


def _is_unresolved_self_like_endpoint(normalized_name: str, turn_role: str) -> bool:
    """True when endpoint closure may retain this as an ORDINARY self-like entity.

    This helper does **not** establish identity and does **not** assign the canonical UUID. It only
    rewrites equivalent endpoint spellings to the display name ``user`` and lets ordinary Graphiti
    resolution decide where that node goes.

    ASSISTANT TURNS ARE EXCLUDED (structured ``turn_role``). A ``user -> X`` edge on an assistant
    turn is the model restating what the human already said in their own turn.
    """
    if turn_role == "assistant":
        return False
    return normalized_name in _SELF_THIRD_PERSON or normalized_name in _SELF_FIRST_PERSON


def _contains_token_sequence(haystack: list[str], needle: list[str]) -> bool:
    """True when `needle` appears as a contiguous run of whole tokens in `haystack` (CF-192)."""
    if not needle or len(needle) > len(haystack):
        return False
    first = needle[0]
    span = len(needle)
    for i, token in enumerate(haystack):
        if token == first and haystack[i:i + span] == needle:
            return True
    return False


def _is_synthesizable_endpoint(
    name: Any,
    episode_text: str,
    previous_episode_texts: tuple[str, ...] = (),
) -> bool:
    """Return True when a missing edge endpoint may be materialized as a new entity.

    Conservative on purpose: reject pronoun/role labels outright, and — when extractor
    grounding text is available — require the name to appear literally (whole tokens) in either
    the current episode or the previous episodes Graphiti included in the extraction prompt.
    """
    if not isinstance(name, str):
        return False
    stripped = name.strip()
    if not stripped:
        return False
    if _normalize_endpoint_name(stripped) in _NON_SYNTHESIZABLE_ENDPOINTS:
        return False
    grounding_texts = (episode_text, *previous_episode_texts)
    available_grounding = tuple(
        text for text in grounding_texts if isinstance(text, str) and text
    )
    if available_grounding:
        name_tokens = [t.casefold() for t in _CURRENT_MESSAGE_TOKEN_RE.findall(stripped)]
        if not name_tokens:
            return False
        for text in available_grounding:
            text_tokens = [t.casefold() for t in _CURRENT_MESSAGE_TOKEN_RE.findall(text)]
            if _contains_token_sequence(text_tokens, name_tokens):
                return True
        return False
    return True


def _sanitize_combined_entity(item: Any) -> dict[str, Any] | None:
    """Normalize one raw extracted-entity row, or return None if unusable."""
    if not isinstance(item, dict):
        return None
    item = dict(item)
    name = item.get("name")
    if not isinstance(name, str) or not name.strip():
        # Tolerate the Qwen/DeepSeek key variants the separate-path patch also handles.
        for alt in ("entity_name", "entity"):
            alt_val = item.get(alt)
            if isinstance(alt_val, str) and alt_val.strip():
                name = alt_val
                break
    if not isinstance(name, str) or not name.strip():
        return None
    try:
        type_id = int(item.get("entity_type_id"))
    except (TypeError, ValueError):
        type_id = -1  # generic Entity (upstream maps out-of-range -> "Entity")
    return {"name": name.strip(), "entity_type_id": type_id}


def _sanitize_combined_edge(item: Any) -> dict[str, Any] | None:
    """Normalize one raw edge row, or return None when an indispensable field is missing."""
    if not isinstance(item, dict):
        return None
    item = dict(item)
    cleaned: dict[str, Any] = {}
    for key in ("source_entity_name", "target_entity_name", "relation_type", "fact"):
        val = item.get(key)
        if not isinstance(val, str) or not val.strip():
            return None  # missing/blank endpoint, relation, or fact -> drop this edge only
        cleaned[key] = val
    idx = item.get("episode_indices")
    if isinstance(idx, list):
        clean_idx = [i for i in idx if isinstance(i, int) and not isinstance(i, bool)]
        cleaned["episode_indices"] = clean_idx or [0]
    else:
        cleaned["episode_indices"] = [0]
    return cleaned

_CURRENT_MESSAGE_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")
