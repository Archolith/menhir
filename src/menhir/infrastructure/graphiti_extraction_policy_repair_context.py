"""Relationless-repair context loading and subject-endpoint binding.

Part of menhir.infrastructure.graphiti_extraction_policy; re-exported by that facade.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from menhir.domain.namespace import namespace_to_group_id
from menhir.domain.self_identity import proves_self_subject
from menhir.infrastructure.self_binding import (
    InvalidSelfSubjectDeclarationError,
    SelfBindMode,
    SelfBindOutcome,
    SelfBindResult,
    bind_canonical_self,
)
from menhir.infrastructure.graphiti_candidate_capture import (
    active_candidate_capture,
    mark_capture_incomplete,
)
from menhir.infrastructure.model_profiles import (
    ModelProfile,
    resolve_model_profile,
)
from menhir.infrastructure.graphiti_extraction_policy_core import (
    logger,
    CombinedExtractionReceipt,
)
from menhir.infrastructure.graphiti_extraction_policy_endpoints import (
    _is_reserved_subject_marker,
)
from menhir.infrastructure.graphiti_extraction_policy_instructions import (
    _unresolved_author_aliases,
    _RELATIONLESS_REPAIR_CONTEXT_MAX_CHARS,
)


def _model_profile_for_clients(clients: Any) -> ModelProfile:
    """Profile of the extraction LLM; anything without a string model name gets the default."""
    llm = getattr(clients, "llm_client", None)
    config = getattr(llm, "config", None)
    model = getattr(llm, "model", None)
    if not isinstance(model, str):
        model = getattr(config, "model", None)
    base_url = getattr(config, "base_url", None)
    return resolve_model_profile(
        model if isinstance(model, str) else None,
        endpoint=base_url if isinstance(base_url, str) else None,
    )


def _load_relationless_repair_context(
    receipt: CombinedExtractionReceipt,
) -> tuple[str, ...]:
    """Load and bound adjacent transcript turns once, failing open to the existing repair path."""

    loader = receipt.relationless_repair_context_loader
    receipt.relationless_repair_context_loader = None
    if loader is None:
        return ()
    try:
        loaded = loader()
    except Exception:
        logger.warning(
            "Unable to load adjacent transcript context for relationless repair episode_id=%s",
            receipt.episode_key,
            exc_info=True,
        )
        return ()

    remaining = _RELATIONLESS_REPAIR_CONTEXT_MAX_CHARS
    bounded_reversed: list[str] = []
    kept_turn_ids_reversed: list[str] = []
    for raw_item in reversed(tuple(loaded or ())):
        # Old loader shape: texts only. New shape: (turn_id, text) pairs.
        if isinstance(raw_item, (tuple, list)) and len(raw_item) == 2:
            turn_id, raw_text = raw_item
        else:
            turn_id, raw_text = None, raw_item
        text = str(raw_text or "").strip()
        if not text or remaining <= 0:
            continue
        if len(text) > remaining:
            text = text[-remaining:]
        bounded_reversed.append(text)
        if turn_id:
            kept_turn_ids_reversed.append(str(turn_id))
        remaining -= len(text)
    for turn_id in reversed(kept_turn_ids_reversed):
        if turn_id not in receipt.repair_turn_ids:
            receipt.repair_turn_ids.append(turn_id)
    return tuple(reversed(bounded_reversed))


#: The section delimiters graphiti's prompt templates wrap `previous_episodes` in (CF-194).
_PROMPT_SECTION_TAGS = ("<PREVIOUS MESSAGES>", "</PREVIOUS MESSAGES>",
                        "<CURRENT MESSAGE>", "</CURRENT MESSAGE>")


def _neutralize_prompt_delimiters(text: str) -> str:
    """Defang the prompt's own structural tags inside attacker-influenced context text."""
    out = text
    for tag in _PROMPT_SECTION_TAGS:
        if tag.lower() in out.lower():
            lowered, needle, cursor, pieces = out.lower(), tag.lower(), 0, []
            while True:
                hit = lowered.find(needle, cursor)
                if hit == -1:
                    pieces.append(out[cursor:])
                    break
                pieces.append(out[cursor:hit])
                pieces.append(out[hit:hit + len(tag)].replace("<", "(").replace(">", ")"))
                cursor = hit + len(tag)
            out = "".join(pieces)
            lowered = out.lower()
    return out


def _relationless_repair_previous_episodes(
    episode: Any,
    previous_episodes: list[Any],
    context_texts: tuple[str, ...],
) -> list[Any]:
    """Append raw adjacent turns through Graphiti's native previous-episode prompt channel."""

    if not context_texts:
        return previous_episodes

    from graphiti_core.nodes import EpisodeType, EpisodicNode
    from graphiti_core.utils.datetime_utils import utc_now

    episodes = episode if isinstance(episode, list) else [episode]
    primary_episode = episodes[0]
    now = utc_now()
    if active_candidate_capture() is not None:
        # #469: under capture the wall clock is a hidden input; use the episode's recorded time.
        recorded = getattr(primary_episode, "valid_at", None) or getattr(primary_episode, "created_at", None)
        if recorded is None:
            mark_capture_incomplete("clock_utc_now_in_relationless_repair")
        else:
            now = recorded
    valid_at = getattr(primary_episode, "valid_at", None) or now
    created_at = getattr(primary_episode, "created_at", None) or valid_at
    repair_context_episodes = [
        EpisodicNode(
            name=f"menhir-relationless-repair-context-{index}",
            group_id=str(getattr(primary_episode, "group_id", "") or ""),
            labels=[],
            source=EpisodeType.message,
            source_description="menhir_relationless_repair_context",
            content=_neutralize_prompt_delimiters(text),
            created_at=created_at,
            valid_at=valid_at,
        )
        for index, text in enumerate(context_texts)
    ]
    return [*(previous_episodes or []), *repair_context_episodes]


def _needs_relationless_repair(
    receipt: CombinedExtractionReceipt | None,
    edges: list[Any],
) -> bool:
    """True only for an entity-bearing, edge-empty first pass that sanitation could not repair."""
    return bool(
        receipt is not None
        and receipt.raw_entity_count > 0
        and receipt.raw_edge_count == 0
        and receipt.list_membership_edges_added == 0
        and not receipt.assistant_self_only_relationless
        and not edges
    )


def _edge_endpoint_uuids(edge: Any) -> set[str]:
    return {str(getattr(edge, "source_node_uuid", "") or ""),
            str(getattr(edge, "target_node_uuid", "") or "")} - {""}


def _bind_subject_endpoint(
    nodes: list[Any],
    edges: list[Any],
    index_map: dict[str, list[int]],
    receipt: CombinedExtractionReceipt,
) -> SelfBindResult:
    """Attach inferred relationships to the preallocated author, atomically before dedup."""
    endpoint = receipt.self_subject_endpoint
    identity = receipt.self_identity
    owned = receipt.self_subject_node
    if (receipt.self_bind_mode is not SelfBindMode.ENFORCE or endpoint is None
            or identity is None or owned is None
            or not proves_self_subject(owned.uuid, identity)
            or owned.name != endpoint.marker
            or owned.group_id != namespace_to_group_id(endpoint.namespace)):
        raise InvalidSelfSubjectDeclarationError("self endpoint lacks its preallocated author")
    if (
        endpoint.episode_uuid != str(receipt.episode_key or "").strip()
        or endpoint.episode_uuid != str(identity.episode_uuid or "").strip()
        or endpoint.namespace != identity.namespace
        or endpoint.turn_evidence_uuid != str(identity.turn_evidence_uuid or "").strip()
    ):
        raise InvalidSelfSubjectDeclarationError("self endpoint scope differs from its receipt")

    reserved = [node for node in nodes if _is_reserved_subject_marker(getattr(node, "name", None))]
    if any(node.name != endpoint.marker for node in reserved):
        raise InvalidSelfSubjectDeclarationError("final payload contains a stale or malformed self-subject marker")
    if len(reserved) > 1:
        raise InvalidSelfSubjectDeclarationError("final payload contains more than one self-subject marker node")
    uuids = [str(getattr(node, "uuid", "") or "") for node in nodes]
    if any(not uuid for uuid in uuids) or len(uuids) != len(set(uuids)):
        raise InvalidSelfSubjectDeclarationError("extracted node UUIDs must be nonblank and unique")
    if owned.uuid in uuids or identity.self_uuid in uuids:
        raise InvalidSelfSubjectDeclarationError("extracted node pre-stamped a reserved self UUID")

    marker_uuid = str(reserved[0].uuid) if reserved else ""
    if reserved:
        if getattr(reserved[0], "group_id", None) != owned.group_id:
            raise InvalidSelfSubjectDeclarationError("marker node has a foreign physical group")
        marker_edges = [edge for edge in edges if marker_uuid in {
            str(getattr(edge, "source_node_uuid", "")), str(getattr(edge, "target_node_uuid", ""))
        }]
        if not marker_edges:
            raise InvalidSelfSubjectDeclarationError("marker node is not an endpoint of a current-episode edge")
        if not receipt.graphiti_episode_uuid or any(
            receipt.graphiti_episode_uuid not in (getattr(edge, "episodes", None) or [])
            for edge in marker_edges
        ):
            raise InvalidSelfSubjectDeclarationError("marker edge lacks current Graphiti episode attribution")
        if 0 not in index_map.get(marker_uuid, []):
            raise InvalidSelfSubjectDeclarationError("marker node lacks current-episode index attribution")

    # An ambiguous alias is never guessed into the author or persisted as a substitute self.
    unsafe = _unresolved_author_aliases(nodes, receipt)
    rejected = [edge for edge in edges if unsafe & _edge_endpoint_uuids(edge)]
    rejected_ids = {id(edge) for edge in rejected}
    kept_edges = [edge for edge in edges if id(edge) not in rejected_ids]
    retained = set().union(*(_edge_endpoint_uuids(edge) for edge in kept_edges))
    removed = unsafe | (set().union(*(_edge_endpoint_uuids(edge) for edge in rejected)) - retained)
    kept_nodes = [node for node in nodes if node.uuid not in removed]
    candidate_edges = deepcopy(kept_edges)
    candidate_index = {uuid: list(indices) for uuid, indices in index_map.items() if uuid not in removed}
    referenced = bool(marker_uuid and marker_uuid in retained)
    if referenced:
        author = deepcopy(owned)
        kept_nodes = [author if node.uuid == marker_uuid else node for node in kept_nodes]
        candidate_index[author.uuid] = candidate_index.pop(marker_uuid)
        for edge in candidate_edges:
            for attr in ("source_node_uuid", "target_node_uuid"):
                if getattr(edge, attr, None) == marker_uuid:
                    setattr(edge, attr, author.uuid)
        result = bind_canonical_self(kept_nodes, candidate_edges, candidate_index, identity, receipt.self_bind_mode)
    else:
        result = SelfBindResult(SelfBindOutcome.NO_SELF_CANDIDATE, mode=receipt.self_bind_mode)

    # Publish only after transport validation, copies, quarantine, and binding all succeeded.
    nodes[:] = kept_nodes
    edges[:] = candidate_edges
    index_map.clear()
    index_map.update(candidate_index)
    receipt.unresolved_author_nodes_suppressed = len(unsafe)
    receipt.unresolved_author_edges_suppressed = len(rejected)
    if unsafe:
        logger.info("Unresolved author references withheld episode_id=%s nodes=%d edges=%d",
                    receipt.episode_key, len(unsafe), len(rejected))
    return result
