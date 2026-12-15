"""Canonical-self and inferred-self binding records during sanitization.

Part of menhir.infrastructure.graphiti_extraction_policy; re-exported by that facade.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from menhir.domain.namespace import namespace_to_group_id
from menhir.domain.self_identity import (
    INFERRED_ENDPOINT_MARKER_PREFIX,
    INFERRED_SELF_TIER,
    SelfEvidenceKind,
    inferred_self_uuid_for_namespace,
    is_self_alias,
    self_uuid_for_namespace,
)
from menhir.infrastructure.self_binding import (
    AmbiguousSelfBindingError,
    InvalidSelfSubjectDeclarationError,
    SelfBindMode,
    SelfBindOutcome,
    SelfBindResult,
    bind_canonical_self,
    bind_inferred_self,
)
from menhir.infrastructure.graphiti_extraction_policy_core import (
    logger,
    CombinedExtractionReceipt,
)
from menhir.infrastructure.graphiti_extraction_policy_endpoints import (
    _is_reserved_inferred_marker,
)
from menhir.infrastructure.graphiti_extraction_policy_repair_context import (
    _edge_endpoint_uuids,
    _bind_subject_endpoint,
)


def _record_self_binding(
    nodes: list[Any],
    edges: list[Any],
    index_map: dict[str, list[int]],
    receipt: CombinedExtractionReceipt,
) -> SelfBindResult:
    """Run the binding decision and record it, without letting telemetry break extraction."""
    try:
        identity = receipt.self_identity
        if (
            identity is not None
            and identity.evidence_kind is SelfEvidenceKind.EXPLICIT_SELF_SUBJECT
            and str(identity.episode_uuid or "").strip()
            != str(receipt.episode_key or "").strip()
        ):
            raise InvalidSelfSubjectDeclarationError(
                f"declared self subject belongs to episode {identity.episode_uuid!r}, not active "
                f"episode {receipt.episode_key!r}; refusing to bind"
            )
        result = (
            _bind_subject_endpoint(nodes, edges, index_map, receipt)
            if receipt.self_subject_endpoint is not None
            else bind_canonical_self(nodes, edges, index_map, identity, receipt.self_bind_mode)
        )
    except AmbiguousSelfBindingError:
        result = SelfBindResult(
            outcome=SelfBindOutcome.AMBIGUOUS,
            mode=receipt.self_bind_mode,
            self_like_without_subject_authority=sum(
                1 for n in nodes if is_self_alias(getattr(n, "name", None))
            ),
        )
        _record_self_binding_decision(result, receipt)
        if receipt.self_bind_mode is SelfBindMode.OBSERVE:
            return result
        raise
    _record_self_binding_decision(result, receipt)
    return result


def _record_self_binding_decision(
    result: SelfBindResult, receipt: CombinedExtractionReceipt
) -> None:
    try:
        from menhir.infrastructure.telemetry.recorders import record_lifecycle_event

        record_lifecycle_event(
            component="self_binding",
            event="canonical_self_decision",
            state=str(result.outcome),
            episode_uuid=receipt.episode_key or None,
            details=result.telemetry_details(receipt.self_identity),
        )
    except Exception:  # noqa: BLE001 - observability must never fail an ingest
        logger.exception("Failed to record canonical-self binding telemetry")


def _inferred_prefix_collides(*texts: Any) -> bool:
    prefix = INFERRED_ENDPOINT_MARKER_PREFIX.casefold()
    return any(isinstance(text, str) and prefix in text.casefold() for text in texts)


def _withdraw_inferred_endpoint(receipt: CombinedExtractionReceipt, where: str) -> None:
    """Fall back to ordinary extraction; the sanitizer guard still drops any marker-shaped name."""
    logger.warning(
        "Inferred-user marker prefix occurs in %s; withdrawing the inferred endpoint episode_id=%s",
        where, receipt.episode_key,
    )
    receipt.inferred_subject_endpoint = None
    receipt.inferred_subject_node = None


def _quarantine_inferred_markers(
    nodes: list[Any], edges: list[Any], index_map: dict[str, list[int]],
) -> int:
    """Remove every inferred-marker node and each edge touching it, in place. Returns the count."""
    marked_nodes = [
        node for node in nodes if _is_reserved_inferred_marker(getattr(node, "name", None))
    ]
    # Nodes are selected by identity, never by uuid: a blank or duplicated uuid (the very error
    # that routes here) would otherwise take unrelated nodes with it.
    marked = {str(getattr(node, "uuid", "") or "") for node in marked_nodes} - {""}
    # Marker text in any edge's name or fact is as unsafe as marker endpoints, incident or not.
    kept_edges = [
        edge for edge in edges
        if not (marked & _edge_endpoint_uuids(edge))
        and not any(
            _is_reserved_inferred_marker(getattr(edge, attr, None)) for attr in ("name", "fact")
        )
    ]
    if not marked_nodes and len(kept_edges) == len(edges):
        return 0
    removed = len(marked_nodes) + len(edges) - len(kept_edges)
    marked_ids = {id(node) for node in marked_nodes}
    nodes[:] = [node for node in nodes if id(node) not in marked_ids]
    edges[:] = kept_edges
    for uuid in marked:
        index_map.pop(uuid, None)
    return removed


def _bind_inferred_endpoint(
    nodes: list[Any],
    edges: list[Any],
    index_map: dict[str, list[int]],
    receipt: CombinedExtractionReceipt,
) -> SelfBindResult:
    """Attach marker relationships to the Menhir-allocated inferred node, atomically.

    Transport is validated exactly like the anchored endpoint (one marker node, current-episode
    attribution, no pre-stamped self-tier uuid). Work happens on copies; the payload is replaced
    only after ``bind_inferred_self`` succeeds. Raises ``AmbiguousSelfBindingError`` on any
    violation; the caller quarantines the marker rather than persisting it.
    """
    endpoint = receipt.inferred_subject_endpoint
    owned = receipt.inferred_subject_node
    if endpoint is None or owned is None or owned.name != endpoint.marker:
        raise InvalidSelfSubjectDeclarationError("inferred endpoint lacks its preallocated node")
    if endpoint.episode_uuid != str(receipt.episode_key or "").strip():
        raise InvalidSelfSubjectDeclarationError("inferred endpoint scope differs from its receipt")
    if owned.group_id != namespace_to_group_id(endpoint.namespace):
        raise InvalidSelfSubjectDeclarationError("inferred node has a foreign physical group")

    reserved = [n for n in nodes if _is_reserved_inferred_marker(getattr(n, "name", None))]
    if any(n.name != endpoint.marker for n in reserved) or len(reserved) > 1:
        raise InvalidSelfSubjectDeclarationError("stale, malformed or duplicated inferred marker")
    uuids = [str(getattr(n, "uuid", "") or "") for n in nodes]
    if any(not u for u in uuids) or len(uuids) != len(set(uuids)):
        raise InvalidSelfSubjectDeclarationError("extracted node UUIDs must be nonblank and unique")
    reserved_uuids = {
        owned.uuid,
        inferred_self_uuid_for_namespace(endpoint.namespace),
        self_uuid_for_namespace(endpoint.namespace),
    }
    if reserved_uuids & set(uuids):
        raise InvalidSelfSubjectDeclarationError("extracted node pre-stamped a reserved self UUID")
    if not reserved:
        return SelfBindResult(
            SelfBindOutcome.NO_SELF_CANDIDATE, mode=SelfBindMode.ENFORCE, tier=INFERRED_SELF_TIER
        )

    marker_uuid = str(reserved[0].uuid)
    if getattr(reserved[0], "group_id", None) != owned.group_id:
        raise InvalidSelfSubjectDeclarationError("inferred marker node has a foreign physical group")
    marker_edges = [e for e in edges if marker_uuid in _edge_endpoint_uuids(e)]
    if not marker_edges:
        raise InvalidSelfSubjectDeclarationError("inferred marker is not an edge endpoint")
    if not receipt.graphiti_episode_uuid or any(
        receipt.graphiti_episode_uuid not in (getattr(e, "episodes", None) or [])
        for e in marker_edges
    ):
        raise InvalidSelfSubjectDeclarationError("inferred marker edge lacks current attribution")
    if 0 not in index_map.get(marker_uuid, []):
        raise InvalidSelfSubjectDeclarationError("inferred marker lacks current index attribution")

    author = deepcopy(owned)
    candidate_nodes = [author if n.uuid == marker_uuid else n for n in nodes]
    candidate_edges = deepcopy(edges)
    for edge in candidate_edges:
        for attr in ("source_node_uuid", "target_node_uuid"):
            if getattr(edge, attr, None) == marker_uuid:
                setattr(edge, attr, author.uuid)
    candidate_index = {uuid: list(idx) for uuid, idx in index_map.items()}
    candidate_index[author.uuid] = candidate_index.pop(marker_uuid)
    result = bind_inferred_self(
        candidate_nodes, candidate_edges, candidate_index,
        namespace=endpoint.namespace, keeper_uuid=author.uuid, marker=endpoint.marker,
    )
    nodes[:] = candidate_nodes
    edges[:] = candidate_edges
    index_map.clear()
    index_map.update(candidate_index)
    return result


def _record_inferred_binding(
    nodes: list[Any],
    edges: list[Any],
    index_map: dict[str, list[int]],
    receipt: CombinedExtractionReceipt,
) -> SelfBindResult | None:
    """Bind the inferred tier, or quarantine its marker. Never fails the extraction.

    The tier carries no authority, so a refused transport costs the marker's edges, not the
    episode. Nothing marker-shaped is ever handed to resolution.
    """
    if receipt.inferred_subject_endpoint is None:
        receipt.inferred_marker_items_suppressed += _quarantine_inferred_markers(
            nodes, edges, index_map
        )
        return None
    try:
        result = _bind_inferred_endpoint(nodes, edges, index_map, receipt)
    except AmbiguousSelfBindingError as exc:
        logger.warning(
            "Inferred-user marker refused episode_id=%s reason=%s", receipt.episode_key, exc
        )
        receipt.inferred_marker_items_suppressed += _quarantine_inferred_markers(
            nodes, edges, index_map
        )
        result = SelfBindResult(
            SelfBindOutcome.AMBIGUOUS, mode=SelfBindMode.ENFORCE, tier=INFERRED_SELF_TIER
        )
    try:
        from menhir.infrastructure.telemetry.recorders import record_lifecycle_event

        details = result.telemetry_details(None)
        details["namespace"] = receipt.inferred_subject_endpoint.namespace
        details["marker_items_suppressed"] = receipt.inferred_marker_items_suppressed
        record_lifecycle_event(
            component="self_binding",
            event="inferred_self_decision",
            state=str(result.outcome),
            episode_uuid=receipt.episode_key or None,
            details=details,
        )
    except Exception:  # noqa: BLE001 - observability must never fail an ingest
        logger.exception("Failed to record inferred-self binding telemetry")
    return result
