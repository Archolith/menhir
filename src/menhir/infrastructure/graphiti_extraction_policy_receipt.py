"""Extraction receipts: titled-list parsing, policy-empty classification, receipt lifecycle, anchored-time slots.

Part of menhir.infrastructure.graphiti_extraction_policy; re-exported by that facade.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
)

from menhir.domain.namespace import namespace_to_group_id
from menhir.domain.turn_role import TURN_ROLES
from menhir.domain.self_identity import (
    InferredSubjectEndpointEnvelope,
    SelfEvidenceKind,
    SelfIdentityContext,
    SelfSubjectEndpointEnvelope,
    declare_self_subject,
)
from menhir.infrastructure.self_binding import (
    InvalidSelfSubjectDeclarationError,
    SelfBindMode,
)
from menhir.infrastructure.graphiti_extraction_policy_core import (
    CombinedExtractionReceipt,
    _extraction_receipt,
    _LIST_TITLE_RE,
    _LIST_BULLET_RE,
    _LIST_ITEM_MAX_WORDS,
    _LIST_VERB_RE,
    _ASSISTANT_POLICY_SELF_LABELS,
)
from menhir.infrastructure.graphiti_extraction_policy_instructions import (
    _is_claimless_question,
)


def parse_titled_list(episode_text: str) -> tuple[str, list[str]] | None:
    """Parse ``title:\n item\n item...`` into (title, items), or None when it is not clearly a list.

    DELIBERATELY STRICT -- refusing a real list costs one enrichment that behaves exactly as it does
    today, while accepting prose invents membership edges that are silently wrong.

      * the first line must contain ':' -- an explicit author-written "a list follows" marker
      * at least 3 items, so a colon in ordinary prose cannot produce a two-node "list"
      * every item <= 6 words, free of sentence punctuation, and free of allowlisted verbs
        (`_LIST_VERBS`) -- items are NAMES, not clauses
      * ONE non-conforming item refuses the WHOLE block (no partial parse)

    The FIRST ITEM MAY SIT ON THE TITLE LINE (`agents names below:Admon`). Returns names exactly as
    written, minus bullet decoration; deduplication is left to resolution.
    """
    text = str(episode_text or "")
    if ":" not in text or "\n" not in text:
        return None
    body = text
    lines = [ln.strip() for ln in body.splitlines()]
    lines = [ln for ln in lines if ln]
    if len(lines) < 3:                      # title line + >= 2 more; item count is checked below
        return None

    m = _LIST_TITLE_RE.match(lines[0])
    if m is None:
        return None
    title = m.group("title").strip()
    if not title or len(title.split()) > 8:
        return None
    # A speaker or self label is never a container: text a caller still sends as `user: a\nb\nc`
    # must not mint MEMBER_OF edges into the self entity (#271 removed the prefix strip).
    # Whitespace-collapsed, as endpoint names are: "the  user" and "the\xa0user" are "the user".
    label = " ".join(title.lower().split())
    if label in TURN_ROLES or label in _ASSISTANT_POLICY_SELF_LABELS:
        return None

    # An item on the title line counts as the first item, not as part of the title.
    first = m.group("first").strip()
    items: list[str] = []
    for raw in ([first] if first else []) + lines[1:]:
        item = _LIST_BULLET_RE.sub("", raw).strip().rstrip(",;")
        if not item:
            return None
        if len(item.split()) > _LIST_ITEM_MAX_WORDS:
            return None
        if _LIST_VERB_RE.match(item):       # leading verb + object => a clause, not a name
            return None
        if any(ch in item for ch in ".!?"):  # sentence punctuation => prose, refuse the block
            return None
        items.append(item)
    if len(items) < 3:
        return None
    return title, items


def is_policy_empty_extraction(receipt: "CombinedExtractionReceipt | None") -> bool:
    """True when an empty extraction is an intentional no-op, not a collapse to be retried.

    An assistant turn that only restates the human's own facts (`user -> X`) has every edge
    suppressed by design, which leaves nothing to persist. That is the CORRECT outcome, and it is
    deterministic. Real collapses remain visible because either every surviving raw edge must be
    accounted for as echo, or every relationless entity must be a self label on a turn whose
    structured role (receipt `turn_role`) is assistant.

    A claimless question ("What would you like to know about LG's 4K smart TVs?") names a topic
    but asserts nothing. When its repair pass returns an EMPTY payload, the two passes agree there
    is no fact, as a first-pass empty would. A declarative or first-person turn never qualifies.

    A bare entity mention (the whole turn is just a name, e.g. "Paul Frankl") states no
    relationship; when both passes return only that one entity (or the repair returns nothing),
    the empty result is the correct extraction.
    """
    return policy_empty_reason(receipt) is not None


#: Durable labels for `policy_empty_reason`, stored on the READY Episodic row.
POLICY_EMPTY_REASONS = frozenset({
    "assistant_self_only",
    "claimless_question",
    "bare_entity_mention",
    "both_passes_self_only",
    "context_unsupported_repair_edges",
    "unresolved_author_suppressed",
    "self_echo_suppressed",
    "mixed_policy_suppression",
})


def policy_empty_reason(receipt: "CombinedExtractionReceipt | None") -> str | None:
    """Which `is_policy_empty_extraction` clause holds, or None when the empty is not policy."""
    if receipt is None:
        return None
    if receipt.assistant_self_only_relationless:
        return "assistant_self_only"
    if (receipt.relationless_repair_attempted
            and not receipt.relationless_repair_succeeded
            and receipt.repair_payload_empty
            and _is_claimless_question(receipt.episode_text)):
        return "claimless_question"
    if (receipt.relationless_repair_attempted
            and not receipt.relationless_repair_succeeded
            and receipt.initial_bare_name_only
            and (receipt.repair_bare_name_only or receipt.repair_payload_empty)):
        return "bare_entity_mention"
    if (receipt.relationless_repair_attempted
            and not receipt.relationless_repair_succeeded
            and receipt.initial_self_only_entities
            and receipt.repair_self_only_entities):
        return "both_passes_self_only"
    usable_repair_edges = receipt.raw_edge_count - receipt.malformed_edges_dropped
    if (
        receipt.relationless_repair_attempted
        and not receipt.relationless_repair_succeeded
        and receipt.initial_self_only_entities
        and receipt.relationless_repair_context_texts
        and usable_repair_edges > 0
        and receipt.context_unsupported_edges_suppressed >= usable_repair_edges
    ):
        return "context_unsupported_repair_edges"
    if (receipt.unresolved_author_nodes_suppressed > 0
            and receipt.resolved_node_count == 0 and receipt.resolved_edge_count == 0
            and receipt.unresolved_author_edges_suppressed > 0
            and receipt.unresolved_author_edges_suppressed
            >= receipt.raw_edge_count - receipt.malformed_edges_dropped):
        return "unresolved_author_suppressed"
    return _edge_suppression_reason(receipt)


def _edge_suppression_reason(receipt: "CombinedExtractionReceipt") -> str | None:
    """Label an extraction whose usable edges were all suppressed by policy, else None."""
    usable_edges = receipt.raw_edge_count - receipt.malformed_edges_dropped
    if receipt.raw_edge_count <= 0 or usable_edges <= 0:
        return None
    if receipt.self_echo_edges_suppressed >= usable_edges:
        return "self_echo_suppressed"
    # The three suppressors act on disjoint edges (grounding, then echo, then author), so their
    # counts add. No single clause covers an extraction that policy emptied by several of them.
    suppressed = (
        receipt.self_echo_edges_suppressed
        + receipt.context_unsupported_edges_suppressed
        + receipt.unresolved_author_edges_suppressed
    )
    if receipt.resolved_edge_count == 0 and suppressed >= usable_edges:
        return "mixed_policy_suppression"
    return None


def begin_extraction_receipt(
    episode_key: str,
    episode_text: str,
    *,
    source_description: str = "",
    relationless_repair_context_loader: Callable[[], tuple[str | tuple[str, str], ...]] | None = None,
    self_identity: SelfIdentityContext | None = None,
    self_subject_endpoint: SelfSubjectEndpointEnvelope | None = None,
    self_bind_mode: SelfBindMode = SelfBindMode.OFF,
    turn_role: str = "unknown",
    inferred_subject_endpoint: InferredSubjectEndpointEnvelope | None = None,
    inferred_bind_mode: SelfBindMode = SelfBindMode.OFF,
) -> CombinedExtractionReceipt:
    """Create and activate a fresh receipt for the current episode (call in the parent task).

    ``self_identity`` must be constructed by the caller from the claimed episode's persisted,
    gate-approved metadata. Omitting it fails closed: extraction proceeds with no self binding.
    """
    normalized_episode_key = str(episode_key or "")
    if inferred_subject_endpoint is not None:
        if inferred_bind_mode is not SelfBindMode.ENFORCE:
            raise InvalidSelfSubjectDeclarationError(
                "an inferred endpoint may be activated only in enforce mode"
            )
        if self_subject_endpoint is not None:
            raise InvalidSelfSubjectDeclarationError(
                "one marker per prompt: inferred and anchored endpoints are exclusive"
            )
        if inferred_subject_endpoint.episode_uuid != normalized_episode_key.strip() or (
            self_identity is not None
            and inferred_subject_endpoint.namespace != self_identity.namespace
        ):
            raise InvalidSelfSubjectDeclarationError(
                "inferred endpoint scope does not match its extraction receipt"
            )
    if self_subject_endpoint is not None:
        if self_bind_mode is not SelfBindMode.ENFORCE:
            raise InvalidSelfSubjectDeclarationError(
                "a self-subject endpoint may be activated only in enforce mode"
            )
        if (
            self_identity is None
            or self_identity.evidence_kind is not SelfEvidenceKind.TRUSTED_USER_TURN
        ):
            raise InvalidSelfSubjectDeclarationError(
                "a self-subject endpoint requires trusted user-turn evidence"
            )
        if (
            self_subject_endpoint.episode_uuid != normalized_episode_key.strip()
            or self_subject_endpoint.episode_uuid
            != str(self_identity.episode_uuid or "").strip()
            or self_subject_endpoint.namespace != self_identity.namespace
            or self_subject_endpoint.turn_evidence_uuid
            != str(self_identity.turn_evidence_uuid or "").strip()
        ):
            raise InvalidSelfSubjectDeclarationError(
                "self-subject endpoint scope does not match its extraction receipt"
            )
    receipt = CombinedExtractionReceipt(
        episode_key=normalized_episode_key,
        episode_text=str(episode_text or ""),
        turn_role=turn_role,
        source_description=str(source_description or ""),
        relationless_repair_context_loader=relationless_repair_context_loader,
        self_identity=self_identity,
        self_subject_endpoint=self_subject_endpoint,
        self_bind_mode=self_bind_mode,
    )
    if self_subject_endpoint is not None:
        from graphiti_core.nodes import EntityNode
        from graphiti_core.utils.datetime_utils import utc_now

        # This is the only production declaration producer. It selects a node Menhir CREATED,
        # before any model output, never a UUID selected by the extractor or a language parser.
        receipt.self_subject_node = EntityNode(
            name=self_subject_endpoint.marker,
            group_id=namespace_to_group_id(self_subject_endpoint.namespace),
            labels=["Entity"],
            created_at=utc_now(),
        )
        receipt.self_identity = declare_self_subject(
            self_identity, subject_node_uuid=receipt.self_subject_node.uuid
        )
    receipt.inferred_bind_mode = inferred_bind_mode
    if inferred_subject_endpoint is not None:
        from graphiti_core.nodes import EntityNode
        from graphiti_core.utils.datetime_utils import utc_now

        # Menhir creates the node; the model may only reference its opaque handle.
        receipt.inferred_subject_endpoint = inferred_subject_endpoint
        receipt.inferred_subject_node = EntityNode(
            name=inferred_subject_endpoint.marker,
            group_id=namespace_to_group_id(inferred_subject_endpoint.namespace),
            labels=["Entity"],
            created_at=utc_now(),
        )
    _extraction_receipt.set(receipt)
    return receipt


#: Token of the GraphitiClient.add_episode invocation running in this context. Bound by the
#: caller before the native call, so the hook (a child task) inherits it and stamps it on the
#: anchored-time report. A receipt shared by concurrent calls cannot hand one call's report to
#: another (test_anchored_time_persist_owner.py).
anchored_time_owner: ContextVar[str | None] = ContextVar("menhir_anchored_time_owner", default=None)


@dataclass
class AnchoredTimeSlot:
    """Per-call holder for one add_episode invocation's anchored-time report.

    The receipt slot is shared by concurrent calls on one receipt, so a later call can replace
    an earlier call's report there before that call's edge-expiry hook or persist reads it
    (P3b-3). This holder is bound per call and handed to child tasks by reference.
    """

    owner: str
    report: Any | None = None


anchored_time_slot: ContextVar[AnchoredTimeSlot | None] = ContextVar(
    "menhir_anchored_time_slot", default=None
)


def owned_anchored_time_report(receipt: Any | None, owner: str | None) -> Any | None:
    """The report this call produced: its own slot first, else the owner-checked receipt."""
    if owner is None:
        return None
    slot = anchored_time_slot.get()
    report = slot.report if slot is not None and slot.owner == owner else None
    if report is None:
        report = getattr(receipt, "anchored_time", None) if receipt is not None else None
    if report is None or getattr(report, "owner", None) != owner:
        return None
    _follow_uuid_reseed(report)
    return report


def _follow_uuid_reseed(report: Any) -> None:
    """Re-key the report's results to the edges' current uuids (#469 D5). Idempotent.

    ``uuid_seed`` makes the fork replace every extracted edge uuid in place after the extraction
    hook returned; without this the results keep the old uuids, ``decide_edge_expiry`` finds no
    classification and the persist step drops every contract row. A result anchored on another
    fact of the episode names that fact's edge in ``anchor_ref``; it follows the reseed too, or the
    persisted ``time_anchor_ref`` names an edge that does not exist (and differs on every run).
    """
    import dataclasses

    refs = getattr(report, "_edge_refs", None)
    if not refs:
        return
    current = {old: str(getattr(edge, "uuid", "") or "") for old, edge in refs}
    if all(old == new for old, new in current.items()):
        return
    report.results = tuple(
        dataclasses.replace(
            r,
            edge_uuid=current.get(r.edge_uuid, r.edge_uuid),
            anchor_ref=current.get(r.anchor_ref, r.anchor_ref) if r.anchor_ref else r.anchor_ref,
        )
        for r in report.results
    )
    report._edge_refs = [(current[old], edge) for old, edge in refs]


def get_extraction_receipt() -> CombinedExtractionReceipt | None:
    """Return the active extraction receipt for this task, if any."""
    return _extraction_receipt.get()


def clear_extraction_receipt() -> None:
    """Deactivate the extraction receipt (consume-once semantics)."""
    _extraction_receipt.set(None)
