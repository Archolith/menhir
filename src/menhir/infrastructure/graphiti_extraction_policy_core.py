"""Extraction receipt types, shared constants, and lifecycle helpers.

Part of menhir.infrastructure.graphiti_extraction_policy; re-exported by that facade.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import (
    dataclass,
    field,
    replace,
)
import logging
import re
from typing import (
    Any,
    Callable,
)

from menhir.domain.self_identity import (
    InferredSubjectEndpointEnvelope,
    SelfIdentityContext,
    SelfSubjectEndpointEnvelope,
)
from menhir.infrastructure.self_binding import (
    SelfBindMode,
    SelfBindResult,
)


# Kept under the original logger name after the split into topic modules.
logger = logging.getLogger("menhir.infrastructure.graphiti_extraction_policy")


# ---------------------------------------------------------------------------
# Combined-extraction receipt (raw -> final counts, threaded across the child task)
# ---------------------------------------------------------------------------
# graphiti_core's add_episode is spawned inside asyncio.create_task() by
# GraphitiClient._await_add_episode_request, so any ContextVar *rebind* performed
# inside graphiti (child task) does NOT propagate back to the parent task where
# stamp_and_finalize runs. To carry pre-resolution counts across that boundary we
# set a *mutable* receipt object into a ContextVar in the PARENT (add_episode)
# BEFORE the child task is created; the child inherits the same object and mutates
# its fields in place, which the parent then reads. Rebinding the ContextVar inside
# the child would be invisible; mutating the shared object is not.


@dataclass
class CombinedExtractionReceipt:
    """Per-episode receipt distinguishing legitimate-empty from collapsed extraction."""

    episode_key: str = ""
    episode_text: str = ""
    # Speaker from structured data (domain/turn_role.py); never parsed from episode_text.
    turn_role: str = "unknown"
    source_description: str = ""
    #: What the ingestion boundary actually PROVED about this episode's author, carried from the
    #: parent task so the binding seam never has to infer identity from extracted text. ``None``
    #: means no trusted signal was supplied, which fails closed: no self binding. The logical
    #: namespace lives here rather than being inferred from ``group_id``, because logical
    #: ``default`` maps to physical ``""`` and the two must not be conflated.
    self_identity: "SelfIdentityContext | None" = None
    #: Menhir-created author endpoint for one graph-proven evidence projection.  It is separate
    #: from identity evidence because authorship alone must never select an extracted node.
    self_subject_endpoint: "SelfSubjectEndpointEnvelope | None" = None
    #: The actual Menhir-allocated author node, created before model dispatch. Extraction may
    #: reference its handle but never chooses its identity. Binding operates on a copy.
    self_subject_node: Any | None = None
    #: Refusal-only output accounting. Raw evidence survives; an unresolved author reference
    #: is not recovered by persisting another ordinary self node.
    unresolved_author_nodes_suppressed: int = 0
    unresolved_author_edges_suppressed: int = 0
    #: Rollout control for this episode. ``OFF`` reproduces pre-change behavior exactly.
    self_bind_mode: "SelfBindMode" = SelfBindMode.OFF
    #: Outcome of the binding attempt, or ``None`` if binding never ran. Read by the resolver
    #: partition to know which UUID is already authoritative and must skip candidate search.
    self_bind_result: "SelfBindResult | None" = None
    #: Inferred tier (agent-authored episodes). Never set together with the anchored endpoint:
    #: one marker per prompt. The node is Menhir-allocated before dispatch, like the anchored one.
    inferred_subject_endpoint: "InferredSubjectEndpointEnvelope | None" = None
    inferred_subject_node: Any | None = None
    inferred_bind_mode: "SelfBindMode" = SelfBindMode.OFF
    inferred_bind_result: "SelfBindResult | None" = None
    #: Marker transport the inferred tier refused (malformed, duplicated or orphaned marker
    #: nodes and their edges). Removed rather than persisted as ordinary entities.
    inferred_marker_items_suppressed: int = 0
    #: Graphiti's internally allocated primary episode UUID for this extraction.  It differs from
    #: the external pending UUID and is required to prove a marker edge belongs to CURRENT MESSAGES.
    graphiti_episode_uuid: str = ""
    #: Text Graphiti supplied to the extractor as previous conversational context. Missing edge
    #: endpoints may be closed when grounded here even if the current turn uses a pronoun (for
    #: example, previous "Rachel ..." followed by current "She moved to Chicago.").
    previous_episode_texts: tuple[str, ...] = ()
    #: A lazy, bounded loader for adjacent raw transcript turns. Graphiti's ordinary
    #: ``previous_episodes`` contains only enriched episodes, while context-only assistant turns
    #: live exclusively as ``:TurnEvidence``. The loader is called only after an entity-bearing,
    #: edge-empty first pass, so the successful path pays no graph read and sees no extra context.
    relationless_repair_context_loader: Callable[[], tuple[str | tuple[str, str], ...]] | None = None
    #: The exact adjacent turns supplied to the corrective pass. Kept on the receipt so endpoint
    #: closure may ground a repair-emitted endpoint in the same context the model saw.
    relationless_repair_context_texts: tuple[str, ...] = ()
    #: ``TurnEvidence`` ids of the repair-context turns actually kept, recorded when the loader
    #: returns ``(turn_id, text)`` pairs (a texts-only loader records nothing). The publish fence
    #: reads them in ``after_write``; the worker passes ``lambda: receipt.repair_turn_ids``.
    repair_turn_ids: list[str] = field(default_factory=list)
    #: Repair edges rejected because none of their fact/relation/endpoint tokens were grounded in
    #: CURRENT MESSAGES. Native previous-episode context improves recall but can prime the model to
    #: copy a preceding claim; this count makes that deterministic precision guard auditable.
    context_unsupported_edges_suppressed: int = 0
    #: Malformed marker transport removed during sanitation. Identity and literal transport are
    #: structural; semantic attribution remains model inference, not owner confirmation.
    subject_marker_edges_suppressed: int = 0
    raw_entity_count: int = 0
    raw_edge_count: int = 0
    malformed_entities_dropped: int = 0
    malformed_edges_dropped: int = 0
    endpoints_synthesized: int = 0
    resolved_node_count: int = 0
    resolved_edge_count: int = 0
    orphan_nodes_dropped: int = 0
    #: Edges restated inside a fuller edge, and the nodes that left orphaned (profile-gated).
    contained_edges_pruned: int = 0
    contained_orphans_dropped: int = 0
    #: Edges suppressed because they were `user -> X` ECHO on an assistant turn (the human already
    #: stated the fact first-hand in their own turn). When this accounts for every raw edge, the
    #: resulting empty extraction is a POLICY decision, not a collapse -- see
    #: `is_policy_empty_extraction`.
    self_echo_edges_suppressed: int = 0
    #: Membership edges emitted for a TITLED LIST whose items the extractor returned with no relation
    #: between them (see `parse_titled_list`). Counted separately from `endpoints_synthesized` because
    #: the provenance differs: an endpoint is closed to save an edge the model DID state, whereas these
    #: encode membership the list SYNTAX states. Auditable either way.
    list_membership_edges_added: int = 0
    #: A model response containing entities but no usable relationship gets one immediate,
    #: instruction-hardened repair attempt before it can become a visible failure. These fields
    #: make that extra paid call and its outcome explicit in the receipt/error path.
    relationless_repair_attempted: bool = False
    relationless_repair_succeeded: bool = False
    relationless_initial_entity_count: int = 0
    relationless_initial_edge_count: int = 0
    #: An assistant turn that extracts only the canonical human label and no relationship is the
    #: entity-only form of the existing self-echo policy. It contains no first-hand fact to store
    #: and must complete as an intentional empty result rather than paying for a repair that policy
    #: would suppress even if it produced ``user -> X``.
    assistant_self_only_relationless: bool = False
    #: Self-only shape of the FIRST extraction pass: ALL extracted entities were canonical
    #: self-labels and there were zero raw edges, regardless of source role. Recorded separately
    #: from the repair pass because the two passes see different payloads and ONE field would be
    #: overwritten by the second: a first pass that extracted `Seattle` followed by a repair that
    #: returned only `user` must stay a visible collapse, not a policy-empty success.
    initial_self_only_entities: bool = False
    #: Self-only shape of the REPAIR pass, under the same rule. Only meaningful once
    #: ``relationless_repair_attempted`` is set. Both flags together (plus a failed repair) mean
    #: two independent passes agreed the content has nothing extractable
    #: (e.g. "Thanks again for your help!").
    repair_self_only_entities: bool = False
    #: The REPAIR pass's raw payload had no entities and no edges: the model, asked specifically
    #: for the missing relationship, reported nothing extractable. Read before the raw counts are
    #: merged back to the first pass's. Only a claimless question may treat this as policy-empty.
    repair_payload_empty: bool = False
    #: Bare-name shape of the FIRST pass: exactly one raw entity, zero raw edges, the entity
    #: survived sanitization, is not a self label, and its name equals the whole (non-first-person)
    #: episode text after normalization (a turn that is only a name, e.g. "Paul Frankl"). The text
    #: has no sentence punctuation (`. ! ? ;`, newline), no auxiliary verb, and at most 8 words.
    initial_bare_name_only: bool = False
    #: Same bare-name shape for the REPAIR pass. Only meaningful once
    #: ``relationless_repair_attempted`` is set.
    repair_bare_name_only: bool = False
    #: Anchored-time resolver telemetry (``AnchoredTimeReport``). ``None`` when the resolver is
    #: off, which is the default.
    anchored_time: Any | None = None


class CombinedExtractionShapeError(ValueError):
    """The combined-extraction LLM response was valid JSON but not an object (#483).

    Its type name is in ``enrichment_failures._MANUAL_REVIEW_TYPE_NAMES``, so the failure is
    classified as a model-output parse error, not a code bug."""


_extraction_receipt: ContextVar[CombinedExtractionReceipt | None] = ContextVar(
    "menhir_graphiti_extraction_receipt",
    default=None,
)


#: Relation emitted for a titled list. The list SYNTAX states membership -- "agents names below:"
#: followed by seven names asserts those are the agents -- so parsing it is reading the turn, not
#: inferring from it. Kept as one explicit relation rather than a guessed verb.
_MEMBERSHIP_RELATION = "MEMBER_OF"

#: A title line is `<title>:` optionally followed by the FIRST item on the same line. Real turns are
#: typed without care: the roster that motivated this is written `agents names below:Admon\nMagdy...`
#: with no newline after the colon, so requiring the colon to END the line refused the very case this
#: exists for. The colon itself is the load-bearing marker -- an explicit author-written "a list
#: follows" -- and the per-item guards below are what keep prose out, not the line break.
_LIST_TITLE_RE = re.compile(r"^(?P<title>[^:]{2,60}?)\s*:\s*(?P<first>.*)$")

#: Leading bullet/number decoration stripped from an item before it becomes an entity name.
_LIST_BULLET_RE = re.compile(r"^\s*(?:[-*•]|\d{1,2}[.)])\s+")

#: An item must look like a NAME, not a sentence. Verbs and sentence punctuation disqualify the whole
#: block -- one prose line is enough to refuse, because a half-parsed list is worse than none.
_LIST_ITEM_MAX_WORDS = 6

#: Verbs that disqualify an item (and therefore the whole block) under the "items are NAMES, not
#: clauses" rule. A closed, conservative allowlist matched at word boundaries.
_LIST_VERBS: tuple[str, ...] = (
    "buy", "bought", "buying", "purchase", "purchased", "purchasing",
    "walk", "walked", "walking",
    "call", "called", "calling",
    "fix", "fixed", "fixing",
    "ship", "shipped", "shipping",
    "eat", "ate", "eating",
    "get", "got", "getting",
    "make", "made", "making",
    "go", "went", "going",
    "run", "ran", "running",
    "do", "did", "doing",
    "take", "took", "taking",
    "see", "saw", "seen", "seeing",
    "say", "said", "saying",
    "have", "had", "having",
    "finish", "finished", "finishing",
    "complete", "completed", "completing",
    "work", "worked", "working",
    "read", "reading",
    "write", "wrote", "written", "writing",
)
#: Personal pronouns. A NAME does not begin with one; a clause does.
_LIST_CLAUSE_PRONOUNS: tuple[str, ...] = (
    "i", "we", "you", "he", "she", "they", "it", "my", "our", "your", "their",
)

#: An item that BEGINS with a verb or a pronoun and continues is a clause, not a name.
_LIST_VERB_RE = re.compile(
    r"^(?:"
    + "|".join(re.escape(w) for w in (*_LIST_VERBS, *_LIST_CLAUSE_PRONOUNS))
    + r")\s+\S",
    re.IGNORECASE,
)

_SELF_ENTITY_NAME = "user"

#: Labels denoting the HUMAN. DOMAIN: extracted entity NAMES.
_SELF_THIRD_PERSON = frozenset({"user", "the user"})
_SELF_FIRST_PERSON = frozenset({"i", "me", "my", "mine", "myself"})
_ASSISTANT_POLICY_SELF_LABELS = _SELF_THIRD_PERSON | _SELF_FIRST_PERSON

async def _attach_check(
    attacher: Any,
    report: Any,
    receipt: CombinedExtractionReceipt,
    turn: str,
    speech_date: Any,
    facts: list[str],
    inputs: list[Any],
    items: dict[int, dict],
    results: list[Any],
    speech_tz: Any,
) -> list[Any]:
    """Plan 3.1: the candidates are the results the overlay would write; one blind call for the
    episode decides them (V1-V3). No candidate, no call. A failed call leaves every candidate
    ``attach_unverified``."""
    from menhir.infrastructure.anchored_time import plan_overlay
    from menhir.infrastructure.anchored_time_attach import decide_all

    report.attach_prompt_version = str(getattr(attacher, "prompt_version", "") or "")
    report.attach_model = str(getattr(attacher, "model", "") or "") or "unknown"
    candidates = [r for r in results if r.written]
    report.attach_candidates = len(candidates)
    answers: dict[int, dict] | None = {}
    if not candidates:
        report.attach_status = "no_candidates"
    else:
        outcome = await attacher.attach(turn, speech_date, facts)
        report.attach_status, report.attach_latency_s = outcome.status, outcome.latency_s
        answers = outcome.answers if outcome.status == "ok" else None
        if answers is None:
            logger.warning(
                "Anchored-time attach check failed; no time written episode_id=%s status=%s error=%s",
                receipt.episode_key, outcome.status, outcome.error_class or "-",
            )
    final = plan_overlay(inputs, items, speech_date, speech_tz,
                         attach=decide_all(turn, candidates, answers), log_errors=False)  # first pass logged
    report.attach_rejected = sum(r.reason == "attach_rejected" for r in final)
    report.attach_unverified = sum(r.reason == "attach_unverified" for r in final)
    logger.info(
        "Anchored-time attach episode_id=%s status=%s candidates=%d rejected=%d unverified=%d",
        receipt.episode_key, report.attach_status, report.attach_candidates,
        report.attach_rejected, report.attach_unverified,
    )
    return final



#: P3: kinds whose own end is world time, not supersession (a plan's end is not an event's end).
WORLD_END_KINDS = ("point_event", "state")


def _with_world_end(edge: Any, result: Any) -> Any:
    """``result`` with ``world_end`` set for a classified point event or state that carries its
    own ``invalid_at``: that end is world time, not a supersession."""
    invalid_at = getattr(edge, "invalid_at", None)
    if (result.reason == "no_item" or result.kind not in WORLD_END_KINDS
            or invalid_at is None or getattr(edge, "expired_at", None) is not None):
        return result
    return replace(result, world_end=invalid_at)
