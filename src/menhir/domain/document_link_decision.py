"""Pure first-class reviewed link decision values.

This module defines the immutable :class:`LinkDecision` value and its two
pure reviewed transitions: opening a link decision from a claim-targeted
``link`` receipt and closing it with a decision-targeted ``unlink`` receipt.
One decision has exactly one opening link receipt and at most one terminal
unlink receipt; relinking requires a new decision, never a revival.

The opening link receipt is a claim-targeted command, so its
``prior_revision``/``resulting_revision`` describe claim association
revisions and are never compared to the decision's own revision. The unlink
receipt targets this LinkDecision and carries the decision's own 1->2
lineage. These distinct aggregate counters are deliberately never treated as
one monotonic review sequence.

Construction and transitions are integrity shaping only and yield untrusted
candidates: no authentication, verified wrapper, storage, entity existence,
source evidence validation, claim association mutation or automatic clocks
and IDs live here. The ``reviewer`` string on every receipt is data; binding
it to an authenticated principal is a host obligation before any issuance. A
future authenticated core transaction must check current namespace entities
and evidence, enforce one active link per mention, atomically advance claim
association and decision revisions, and own idempotency; this pure type does
not enforce systemwide invariants.
"""

from __future__ import annotations

from dataclasses import dataclass

from menhir.domain.document_claim import LinkPayload, ReviewEntry, UnlinkPayload
from menhir.domain.namespace import namespace_group_id_error

__all__ = [
    "LinkDecision",
    "link_decision_from_review",
    "unlink_decision_from_review",
]

_LINK_STATUSES: frozenset[str] = frozenset({"linked", "unlinked"})


def _require_unique(name: str, values: tuple[str, ...]) -> None:
    if len(set(values)) != len(values):
        raise ValueError(f"{name} must be unique")


def _require_nonblank(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if not value.strip():
        raise ValueError(f"{name} must be non-blank")
    return value


def _require_token(name: str, value: object) -> str:
    text = _require_nonblank(name, value)
    if text != text.strip():
        raise ValueError(f"{name} must be an explicit non-blank already-stripped token")
    return text


def _require_namespace(name: str, value: object) -> str:
    text = _require_nonblank(name, value)
    if text != text.strip():
        raise ValueError(f"{name} must be an explicit non-blank already-stripped token")
    error = namespace_group_id_error(text)
    if error is not None:
        raise ValueError(f"{name} invalid: {error}")
    return text


def _require_revision(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, not a bool")
    if value < 1:
        raise ValueError(f"{name} must be a positive int >= 1")
    return value


@dataclass(frozen=True)
class LinkDecision:
    """One immutable reviewed entity-link decision with its own lineage.

    The decision starts ``linked`` at revision 1 with exactly one opening
    ``link`` receipt whose payload mention and entity exactly match this
    decision's fields. It closes ``unlinked`` at revision 2 with exactly one
    ``unlink`` receipt naming this decision's own ID and carrying the
    decision-local 1->2 revision lineage. The opening receipt's
    prior/resulting revisions describe the claim association and are never
    compared to this decision's revision.
    """

    link_decision_id: str
    namespace: str
    claim_id: str
    mention_id: str
    entity_id: str
    status: str
    history: tuple[ReviewEntry, ...]
    revision: int

    def __post_init__(self) -> None:
        _require_token("link_decision_id", self.link_decision_id)
        _require_namespace("namespace", self.namespace)
        _require_token("claim_id", self.claim_id)
        _require_token("mention_id", self.mention_id)
        _require_token("entity_id", self.entity_id)
        if not isinstance(self.status, str) or self.status not in _LINK_STATUSES:
            raise ValueError(
                f"status must be one of {sorted(_LINK_STATUSES)}, got {self.status!r}"
            )
        _require_revision("revision", self.revision)
        if not isinstance(self.history, tuple):
            raise ValueError("history must be a tuple of ReviewEntry values")
        for entry in self.history:
            if not isinstance(entry, ReviewEntry):
                raise ValueError("history entries must be ReviewEntry values")
        _require_unique("review_id", tuple(e.review_id for e in self.history))
        if self.status == "linked":
            if self.revision != 1:
                raise ValueError("a linked decision must be at revision 1")
            if len(self.history) != 1:
                raise ValueError("a linked decision must have exactly one history entry")
            self._require_opening_entry(self.history[0])
        else:
            if self.revision != 2:
                raise ValueError("an unlinked decision must be at revision 2")
            if len(self.history) != 2:
                raise ValueError(
                    "an unlinked decision must have exactly two history entries"
                )
            self._require_opening_entry(self.history[0])
            self._require_closing_entry(self.history[1])

    def _require_opening_entry(self, entry: ReviewEntry) -> None:
        if entry.decision != "link":
            raise ValueError(
                "the opening history entry must be a link decision, got "
                f"{entry.decision!r}"
            )
        payload = entry.decision_payload
        if not isinstance(payload, LinkPayload):
            raise ValueError("the opening history entry must carry a LinkPayload")
        if payload.mention_id != self.mention_id:
            raise ValueError(
                "the opening link payload mention_id does not match this decision"
            )
        if payload.target_entity_id != self.entity_id:
            raise ValueError(
                "the opening link payload target_entity_id does not match this decision"
            )

    def _require_closing_entry(self, entry: ReviewEntry) -> None:
        if entry.decision != "unlink":
            raise ValueError(
                "the closing history entry must be an unlink decision, got "
                f"{entry.decision!r}"
            )
        payload = entry.decision_payload
        if not isinstance(payload, UnlinkPayload):
            raise ValueError("the closing history entry must carry an UnlinkPayload")
        if payload.link_decision_id != self.link_decision_id:
            raise ValueError(
                "the closing unlink payload does not target this decision"
            )
        if entry.prior_revision != 1 or entry.resulting_revision != 2:
            raise ValueError(
                "the closing unlink entry must carry this decision's own 1->2 lineage"
            )


def link_decision_from_review(
    *,
    link_decision_id: str,
    namespace: str,
    claim_id: str,
    entry: ReviewEntry,
) -> LinkDecision:
    """Open a new linked candidate decision from one claim-targeted receipt.

    The receipt must be a ``link`` entry with a :class:`LinkPayload`; the
    decision's mention and entity are derived from that payload. The
    receipt's prior/resulting revisions describe the claim association and
    are intentionally not compared to the decision's own revision.
    """
    if not isinstance(entry, ReviewEntry):
        raise ValueError("entry must be a ReviewEntry")
    if entry.decision != "link":
        raise ValueError(f"entry must be a link decision, got {entry.decision!r}")
    payload = entry.decision_payload
    if not isinstance(payload, LinkPayload):
        raise ValueError("entry must carry a LinkPayload")
    return LinkDecision(
        link_decision_id=link_decision_id,
        namespace=namespace,
        claim_id=claim_id,
        mention_id=payload.mention_id,
        entity_id=payload.target_entity_id,
        status="linked",
        history=(entry,),
        revision=1,
    )


def unlink_decision_from_review(
    decision: LinkDecision, entry: ReviewEntry
) -> LinkDecision:
    """Close a linked decision with one decision-targeted unlink receipt.

    Only a ``linked`` decision at revision 1 may close, the receipt must be
    an ``unlink`` entry naming this decision's own ID, and the constructor
    validates the decision-local 1->2 lineage. The original decision is
    never mutated; a replaced object with the appended history is returned.
    Idempotent blind retry is a future storage obligation, not a pure
    helper behavior.
    """
    if not isinstance(decision, LinkDecision):
        raise ValueError("decision must be a LinkDecision")
    if decision.status != "linked" or decision.revision != 1:
        raise ValueError("only a linked decision at revision 1 may be unlinked")
    if not isinstance(entry, ReviewEntry):
        raise ValueError("entry must be a ReviewEntry")
    if entry.decision != "unlink":
        raise ValueError(f"entry must be an unlink decision, got {entry.decision!r}")
    payload = entry.decision_payload
    if not isinstance(payload, UnlinkPayload):
        raise ValueError("entry must carry an UnlinkPayload")
    if payload.link_decision_id != decision.link_decision_id:
        raise ValueError("the unlink payload does not target this decision")
    return LinkDecision(
        link_decision_id=decision.link_decision_id,
        namespace=decision.namespace,
        claim_id=decision.claim_id,
        mention_id=decision.mention_id,
        entity_id=decision.entity_id,
        status="unlinked",
        history=decision.history + (entry,),
        revision=2,
    )
