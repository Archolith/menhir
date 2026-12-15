"""Combined-payload sanitization with current-message anchoring.

Part of menhir.infrastructure.graphiti_extraction_policy; re-exported by that facade.
"""

from __future__ import annotations

import re
from typing import Any

from menhir.domain.self_identity import (
    INFERRED_ENDPOINT_MARKER_PREFIX,
    SUBJECT_ENDPOINT_MARKER_PREFIX,
)
from menhir.infrastructure.graphiti_helpers import SYNTHETIC_FACT_PREFIX
from menhir.infrastructure.graphiti_extraction_policy_core import (
    logger,
    CombinedExtractionReceipt,
    CombinedExtractionShapeError,
    _MEMBERSHIP_RELATION,
    _SELF_ENTITY_NAME,
    _SELF_THIRD_PERSON,
    _SELF_FIRST_PERSON,
    _ASSISTANT_POLICY_SELF_LABELS,
)
from menhir.infrastructure.graphiti_extraction_policy_endpoints import (
    _normalize_endpoint_name,
    _active_subject_marker,
    _is_reserved_subject_marker,
    _is_reserved_inferred_marker,
    _NON_SYNTHESIZABLE_ENDPOINTS,
    _subject_marker_guard_active,
    _active_inferred_marker,
    _inferred_marker_guard_active,
    _inferred_marker_rejects_edge,
    _receipt_turn_role,
    _is_unresolved_self_like_endpoint,
    _is_synthesizable_endpoint,
    _sanitize_combined_entity,
    _sanitize_combined_edge,
    _CURRENT_MESSAGE_TOKEN_RE,
)
from menhir.infrastructure.graphiti_extraction_policy_instructions import (
    _is_bare_name_mention,
)
from menhir.infrastructure.graphiti_extraction_policy_receipt import parse_titled_list


_CURRENT_MESSAGE_ANCHOR_STOPWORDS = frozenset(
    {
        "a",
        "advice",
        "an",
        "and",
        "are",
        "assistant",
        "be",
        "been",
        "being",
        "for",
        "fine",
        "from",
        "good",
        "i",
        "in",
        "is",
        "it",
        "me",
        "my",
        "of",
        "okay",
        "on",
        "or",
        "our",
        "point",
        "sounds",
        "starting",
        "sure",
        "thank",
        "thanks",
        "that",
        "the",
        "this",
        "to",
        "think",
        "user",
        "was",
        "we",
        "were",
        "with",
        "yes",
        "you",
        "your",
    }
)


def _current_message_anchor_tokens(episode_text: str) -> set[str]:
    """Meaningful literal tokens an assisted repair must carry back into each emitted edge."""

    current = str(episode_text or "")
    role, separator, body = current.partition(":")
    if separator and role.strip().casefold() in {"user", "assistant", "tool", "agent"}:
        current = body
    return {
        token
        for token in (
            raw.casefold() for raw in _CURRENT_MESSAGE_TOKEN_RE.findall(current)
        )
        if (token.isdigit() or len(token) >= 3)
        and token not in _CURRENT_MESSAGE_ANCHOR_STOPWORDS
    }


#: Edge fields that may serve as EVIDENCE that an edge is grounded in the current turn.
#: `relation_type` is deliberately absent (model-supplied boilerplate).
_EDGE_ANCHOR_EVIDENCE_FIELDS = ("source_entity_name", "target_entity_name", "fact")


def _edge_has_current_message_anchor(edge: dict[str, Any], episode_text: str) -> bool:
    """True when the edge shares a meaningful token with the CURRENT turn."""
    current_tokens = _current_message_anchor_tokens(episode_text)
    if not current_tokens:
        return False
    edge_text = " ".join(
        str(edge.get(field) or "") for field in _EDGE_ANCHOR_EVIDENCE_FIELDS
    )
    edge_tokens = {
        token.casefold() for token in _CURRENT_MESSAGE_TOKEN_RE.findall(edge_text)
    }
    return bool(current_tokens & edge_tokens)


def _is_mintable_list_name(name: str) -> bool:
    """False for pronoun/role labels and reserved marker text, which no list may mint as a node."""
    return (
        _normalize_endpoint_name(name) not in _NON_SYNTHESIZABLE_ENDPOINTS
        and not _is_reserved_subject_marker(name)
        and not _is_reserved_inferred_marker(name)
    )


def _sanitize_combined_payload(
    data: Any,
    receipt: CombinedExtractionReceipt | None,
    episode_text: str,
) -> Any:
    """Sanitize a raw combined-extraction payload and close missing edge endpoints.

    Order (per remediation contract): record raw counts -> drop malformed edge rows
    -> normalize extracted entities -> add missing usable edge endpoints -> hand back
    to Graphiti for its normal resolution. Runs BEFORE ``CombinedExtraction`` is
    validated so a single malformed row cannot invalidate the whole batch.
    """
    if not isinstance(data, dict):
        return data
    data = dict(data)
    raw_entities = data.get("extracted_entities")
    raw_edges = data.get("edges")
    for field, value in (("extracted_entities", raw_entities), ("edges", raw_edges)):
        if value is not None and not isinstance(value, list):
            # A mistyped field is a malformed response, not an empty extraction that would be
            # marked READY with zero facts.
            raise CombinedExtractionShapeError(
                f"malformed JSON response: combined extraction field {field!r} must be a list, "
                f"got {type(value).__name__}"
            )
    raw_entities = raw_entities if isinstance(raw_entities, list) else []
    raw_edges = raw_edges if isinstance(raw_edges, list) else []

    if receipt is not None:
        receipt.raw_entity_count = len(raw_entities)
        receipt.raw_edge_count = len(raw_edges)

    entities: list[dict[str, Any]] = []
    entities_dropped = 0
    for item in raw_entities:
        norm = _sanitize_combined_entity(item)
        if norm is None:
            entities_dropped += 1
            continue
        marker = _active_subject_marker(receipt)
        if (
            _subject_marker_guard_active(receipt)
            and SUBJECT_ENDPOINT_MARKER_PREFIX.casefold() in norm["name"].casefold()
            and norm["name"] != marker
        ):
            # A stale, malformed, or model-invented reserved endpoint is never an ordinary entity.
            entities_dropped += 1
            continue
        if (
            _inferred_marker_guard_active(receipt)
            and INFERRED_ENDPOINT_MARKER_PREFIX.casefold() in norm["name"].casefold()
            and norm["name"] != _active_inferred_marker(receipt)
        ):
            entities_dropped += 1
            continue
        entities.append(norm)

    edges: list[dict[str, Any]] = []
    edges_dropped = 0
    subject_marker_edges_suppressed = 0
    for item in raw_edges:
        norm = _sanitize_combined_edge(item)
        if norm is None:
            edges_dropped += 1
            continue
        marker = _active_subject_marker(receipt)
        if _subject_marker_guard_active(receipt) and any(
            _is_reserved_subject_marker(norm[key]) and norm[key] != marker
            for key in ("source_entity_name", "target_entity_name")
        ):
            edges_dropped += 1
            continue
        if _subject_marker_guard_active(receipt):
            endpoint_uses_marker = any(
                norm[key] == marker
                for key in ("source_entity_name", "target_entity_name")
            )
            marker_text = " ".join(
                norm[key] for key in ("relation_type", "fact")
            )
            marker_occurs_in_text = (
                SUBJECT_ENDPOINT_MARKER_PREFIX.casefold() in marker_text.casefold()
            )
            active_marker_occurs = bool(
                marker and marker.casefold() in marker_text.casefold()
            )
            foreign_marker_occurs = SUBJECT_ENDPOINT_MARKER_PREFIX.casefold() in (
                re.sub(re.escape(marker), "", marker_text, flags=re.IGNORECASE)
                if marker else marker_text
            ).casefold()
            if marker_occurs_in_text and (
                not endpoint_uses_marker or not active_marker_occurs or foreign_marker_occurs
            ):
                edges_dropped += 1
                subject_marker_edges_suppressed += 1
                continue
        if _inferred_marker_guard_active(receipt) and _inferred_marker_rejects_edge(
            norm, _active_inferred_marker(receipt)
        ):
            edges_dropped += 1
            subject_marker_edges_suppressed += 1
            continue
        edges.append(norm)

    context_unsupported_edges = 0
    if (
        receipt is not None
        and receipt.relationless_repair_attempted
        and receipt.relationless_repair_context_texts
        and edges
    ):
        grounded_edges = [
            edge
            for edge in edges
            if _edge_has_current_message_anchor(edge, episode_text)
        ]
        context_unsupported_edges = len(edges) - len(grounded_edges)
        edges = grounded_edges

    known = {_normalize_endpoint_name(e["name"]) for e in entities}
    self_key = _normalize_endpoint_name(_SELF_ENTITY_NAME)
    turn_role = _receipt_turn_role(receipt)
    is_assistant_turn = turn_role == "assistant"
    _all_self_labels = bool(
        entities
        and not raw_edges
        and entities_dropped == 0
        and all(
            _normalize_endpoint_name(entity["name"])
            in _ASSISTANT_POLICY_SELF_LABELS
            for entity in entities
        )
    )
    assistant_self_only_relationless = bool(is_assistant_turn and _all_self_labels)
    synthesized = 0
    self_like_endpoints_retained = 0
    self_echo_edges = 0
    surviving_edges: list[dict[str, Any]] = []
    for edge in edges:
        edge_is_self_echo = False
        for endpoint_key in ("source_entity_name", "target_entity_name"):
            endpoint_name = edge[endpoint_key]
            norm_key = _normalize_endpoint_name(endpoint_name)
            if is_assistant_turn and (
                norm_key in _SELF_THIRD_PERSON or norm_key in _SELF_FIRST_PERSON
            ):
                # This is the assistant restating a fact the human already gave first-hand.
                edge_is_self_echo = True
                break
            if norm_key in known:
                continue
            marker = _active_subject_marker(receipt)
            if marker and endpoint_name == marker:
                # The marker is grounded by the receipt, not by user text.
                entities.append({"name": marker, "entity_type_id": -1})
                known.add(norm_key)
                synthesized += 1
                continue
            inferred_marker = _active_inferred_marker(receipt)
            if inferred_marker and endpoint_name == inferred_marker:
                # Grounded by the receipt's Menhir-allocated node, like the anchored marker.
                entities.append({"name": inferred_marker, "entity_type_id": -1})
                known.add(norm_key)
                synthesized += 1
                continue
            if _is_unresolved_self_like_endpoint(norm_key, turn_role):
                # Normalize the endpoint spelling and materialize it ONCE per payload so Graphiti
                # does not drop the edge. Availability recovery, not identity resolution.
                edge[endpoint_key] = _SELF_ENTITY_NAME
                if self_key not in known:
                    entities.append({"name": _SELF_ENTITY_NAME, "entity_type_id": -1})
                    known.add(self_key)
                self_like_endpoints_retained += 1
                continue
            previous_episode_texts = (
                (
                    *receipt.previous_episode_texts,
                    *receipt.relationless_repair_context_texts,
                )
                if receipt is not None
                else ()
            )
            if _is_synthesizable_endpoint(
                endpoint_name,
                episode_text,
                previous_episode_texts,
            ):
                entities.append({"name": endpoint_name.strip(), "entity_type_id": -1})
                known.add(norm_key)
                synthesized += 1
        if edge_is_self_echo:
            self_echo_edges += 1
            continue
        surviving_edges.append(edge)

    extractor_produced_edges = bool(edges)
    edges = surviving_edges

    # Titled list: the turn states membership through SYNTAX rather than a verb.
    list_edges_added = 0
    if not extractor_produced_edges:
        parsed = parse_titled_list(episode_text)
        if parsed is not None:
            container, items = parsed
            container_key = _normalize_endpoint_name(container)
            extracted_keys = {_normalize_endpoint_name(e["name"]) for e in entities}
            matched = [
                it
                for it in items
                if _normalize_endpoint_name(it) in extracted_keys
                and _is_mintable_list_name(it)
            ]
            if len(matched) >= 3 and _is_mintable_list_name(container):
                if container_key not in extracted_keys:
                    entities.append({"name": container, "entity_type_id": -1})
                    extracted_keys.add(container_key)
                for item in matched:
                    synthetic = _sanitize_combined_edge({
                        "relation_type": _MEMBERSHIP_RELATION,
                        "source_entity_name": item,
                        "target_entity_name": container,
                        "fact": f"{SYNTHETIC_FACT_PREFIX}{item} is listed under {container}",
                        "episode_indices": [0],
                    })
                    if synthetic is None:      # unreachable today; fail closed rather than emit junk
                        continue
                    edges.append(synthetic)
                    list_edges_added += 1

    if receipt is not None:
        receipt.malformed_entities_dropped = entities_dropped
        receipt.malformed_edges_dropped = edges_dropped
        receipt.endpoints_synthesized = synthesized
        receipt.self_echo_edges_suppressed = self_echo_edges
        receipt.list_membership_edges_added = list_edges_added
        receipt.context_unsupported_edges_suppressed = context_unsupported_edges
        receipt.subject_marker_edges_suppressed = subject_marker_edges_suppressed
        receipt.assistant_self_only_relationless = assistant_self_only_relationless
        if receipt.relationless_repair_attempted:
            receipt.repair_self_only_entities = _all_self_labels
        else:
            receipt.initial_self_only_entities = _all_self_labels
        bare_name_only = bool(
            not _all_self_labels
            and len(raw_entities) == 1
            and not raw_edges
            and len(entities) == 1
            and _is_bare_name_mention(entities[0]["name"], episode_text)
        )
        if receipt.relationless_repair_attempted:
            receipt.repair_bare_name_only = bare_name_only
        else:
            receipt.initial_bare_name_only = bare_name_only

    if (
        entities_dropped
        or edges_dropped
        or synthesized
        or self_like_endpoints_retained
        or self_echo_edges
        or list_edges_added
        or context_unsupported_edges
    ):
        logger.info(
            "Combined-extraction sanitation: entities_dropped=%d edges_dropped=%d "
            "endpoints_synthesized=%d self_like_endpoints_retained=%d "
            "self_echo_edges_suppressed=%d "
            "list_membership_edges_added=%d context_unsupported_edges_suppressed=%d "
            "(raw entities=%d edges=%d)",
            entities_dropped,
            edges_dropped,
            synthesized,
            self_like_endpoints_retained,
            self_echo_edges,
            list_edges_added,
            context_unsupported_edges,
            len(raw_entities),
            len(raw_edges),
        )

    data["extracted_entities"] = entities
    data["edges"] = edges
    return data
