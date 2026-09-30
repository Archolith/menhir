"""Boundary tests for pure first-class reviewed link decision values."""

from __future__ import annotations

import pytest

from menhir.domain.document_claim import LinkPayload, ReviewEntry, UnlinkPayload
from menhir.domain.document_link_decision import (
    LinkDecision,
    link_decision_from_review,
    unlink_decision_from_review,
)

NAMESPACE = "menhir_claims"
CLAIM_ID = "claim-1"
LINK_DECISION_ID = "ld-1"
MENTION_ID = "actor-mention-1"
ENTITY_ID = "entity-1"
OPENING_CLAIM_PRIOR = 13
OPENING_CLAIM_RESULTING = 14


def make_opening_entry(
    *,
    review_id: str = "rev-link-1",
    prior: int = OPENING_CLAIM_PRIOR,
    resulting: int = OPENING_CLAIM_RESULTING,
    mention_id: str = MENTION_ID,
    entity_id: str = ENTITY_ID,
    decision: str = "link",
    payload: object | None = None,
) -> ReviewEntry:
    if payload is None:
        payload = LinkPayload(mention_id=mention_id, target_entity_id=entity_id)
    return ReviewEntry(
        review_id=review_id,
        reviewer="alice",
        at="2026-09-29T12:00:00Z",
        decision=decision,
        decision_payload=payload,
        evidence=("ev-1",),
        reason="linked from source",
        prior_revision=prior,
        resulting_revision=resulting,
    )


def make_unlink_entry(
    *,
    review_id: str = "rev-unlink-1",
    link_decision_id: str = LINK_DECISION_ID,
    prior: int = 1,
    resulting: int = 2,
) -> ReviewEntry:
    return ReviewEntry(
        review_id=review_id,
        reviewer="bob",
        at="2026-09-29T13:00:00Z",
        decision="unlink",
        decision_payload=UnlinkPayload(link_decision_id=link_decision_id),
        evidence=("ev-2",),
        reason="relinked to a corrected entity",
        prior_revision=prior,
        resulting_revision=resulting,
    )


def make_linked_decision() -> LinkDecision:
    return link_decision_from_review(
        link_decision_id=LINK_DECISION_ID,
        namespace=NAMESPACE,
        claim_id=CLAIM_ID,
        entry=make_opening_entry(),
    )


class TestLinkDecisionConstruction:
    def test_linked_decision_shape(self) -> None:
        decision = make_linked_decision()
        assert decision.link_decision_id == LINK_DECISION_ID
        assert decision.namespace == NAMESPACE
        assert decision.claim_id == CLAIM_ID
        assert decision.mention_id == MENTION_ID
        assert decision.entity_id == ENTITY_ID
        assert decision.status == "linked"
        assert decision.revision == 1
        assert isinstance(decision.history, tuple)
        assert len(decision.history) == 1
        assert isinstance(decision.history[0], ReviewEntry)
        assert decision.history[0].decision == "link"

    def test_history_must_be_tuple(self) -> None:
        entry = make_opening_entry()
        with pytest.raises(ValueError):
            LinkDecision(
                link_decision_id=LINK_DECISION_ID,
                namespace=NAMESPACE,
                claim_id=CLAIM_ID,
                mention_id=MENTION_ID,
                entity_id=ENTITY_ID,
                status="linked",
                history=[entry],
                revision=1,
            )

    def test_history_entries_must_be_review_entries(self) -> None:
        with pytest.raises(ValueError):
            LinkDecision(
                link_decision_id=LINK_DECISION_ID,
                namespace=NAMESPACE,
                claim_id=CLAIM_ID,
                mention_id=MENTION_ID,
                entity_id=ENTITY_ID,
                status="linked",
                history=(make_opening_entry(), "not-an-entry"),
                revision=1,
            )

    def test_duplicate_history_review_ids_rejected(self) -> None:
        linked = make_linked_decision()
        closing = make_unlink_entry(review_id=linked.history[0].review_id)
        with pytest.raises(ValueError):
            LinkDecision(
                link_decision_id=LINK_DECISION_ID,
                namespace=NAMESPACE,
                claim_id=CLAIM_ID,
                mention_id=MENTION_ID,
                entity_id=ENTITY_ID,
                status="unlinked",
                history=(linked.history[0], closing),
                revision=2,
            )

    def test_unhashable_history_rejected(self) -> None:
        entry = make_opening_entry()
        with pytest.raises(ValueError):
            LinkDecision(
                link_decision_id=LINK_DECISION_ID,
                namespace=NAMESPACE,
                claim_id=CLAIM_ID,
                mention_id=MENTION_ID,
                entity_id=ENTITY_ID,
                status="linked",
                history={entry},
                revision=1,
            )

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("link_decision_id", ""),
            ("link_decision_id", "   "),
            ("link_decision_id", " ld-1"),
            ("link_decision_id", 7),
            ("claim_id", ""),
            ("claim_id", None),
            ("mention_id", ""),
            ("mention_id", " m"),
            ("entity_id", ""),
            ("entity_id", "e1 "),
        ],
    )
    def test_invalid_scalar_ids_rejected(self, field: str, value: object) -> None:
        kwargs = {
            "link_decision_id": LINK_DECISION_ID,
            "namespace": NAMESPACE,
            "claim_id": CLAIM_ID,
            "mention_id": MENTION_ID,
            "entity_id": ENTITY_ID,
        }
        kwargs[field] = value
        with pytest.raises(ValueError):
            LinkDecision(
                status="linked",
                history=(make_opening_entry(),),
                revision=1,
                **kwargs,
            )

    @pytest.mark.parametrize("status", ["open", "LINKED", "", None, 1])
    def test_invalid_status_rejected(self, status: object) -> None:
        with pytest.raises(ValueError):
            LinkDecision(
                link_decision_id=LINK_DECISION_ID,
                namespace=NAMESPACE,
                claim_id=CLAIM_ID,
                mention_id=MENTION_ID,
                entity_id=ENTITY_ID,
                status=status,
                history=(make_opening_entry(),),
                revision=1,
            )

    @pytest.mark.parametrize("revision", [0, -1, True, False, "1", 1.0, None])
    def test_invalid_revision_rejected(self, revision: object) -> None:
        with pytest.raises(ValueError):
            LinkDecision(
                link_decision_id=LINK_DECISION_ID,
                namespace=NAMESPACE,
                claim_id=CLAIM_ID,
                mention_id=MENTION_ID,
                entity_id=ENTITY_ID,
                status="linked",
                history=(make_opening_entry(),),
                revision=revision,
            )

    @pytest.mark.parametrize(
        "namespace", ["", "   ", "menhir:claims", "menhir claims", "Menhir Claims"]
    )
    def test_invalid_namespace_rejected(self, namespace: str) -> None:
        with pytest.raises(ValueError):
            LinkDecision(
                link_decision_id=LINK_DECISION_ID,
                namespace=namespace,
                claim_id=CLAIM_ID,
                mention_id=MENTION_ID,
                entity_id=ENTITY_ID,
                status="linked",
                history=(make_opening_entry(),),
                revision=1,
            )


class TestOpeningReceiptBinding:
    def test_opening_entry_wrong_decision_rejected(self) -> None:
        unlink = make_unlink_entry()
        with pytest.raises(ValueError):
            link_decision_from_review(
                link_decision_id=LINK_DECISION_ID,
                namespace=NAMESPACE,
                claim_id=CLAIM_ID,
                entry=unlink,
            )

    @pytest.mark.parametrize("mention,entity", [("other-mention", ENTITY_ID), (MENTION_ID, "other-entity")])
    def test_opening_helper_derives_targets_from_receipt(self, mention, entity) -> None:
        entry = make_opening_entry(mention_id=mention, entity_id=entity)
        decision = link_decision_from_review(
            link_decision_id=LINK_DECISION_ID, namespace=NAMESPACE, claim_id=CLAIM_ID, entry=entry,
        )
        assert decision.mention_id == mention
        assert decision.entity_id == entity
        assert decision.history == (entry,)

    def test_opening_claim_revisions_do_not_bind_decision_revision(self) -> None:
        entry = make_opening_entry(prior=7, resulting=8)
        decision = link_decision_from_review(
            link_decision_id=LINK_DECISION_ID,
            namespace=NAMESPACE,
            claim_id=CLAIM_ID,
            entry=entry,
        )
        assert decision.revision == 1
        assert entry.prior_revision == 7
        assert entry.resulting_revision == 8

    def test_construction_with_wrong_payload_target_rejected(self) -> None:
        entry = make_opening_entry(mention_id="other-mention")
        with pytest.raises(ValueError):
            LinkDecision(
                link_decision_id=LINK_DECISION_ID,
                namespace=NAMESPACE,
                claim_id=CLAIM_ID,
                mention_id=MENTION_ID,
                entity_id=ENTITY_ID,
                status="linked",
                history=(entry,),
                revision=1,
            )


class TestUnlinkTransition:
    def test_unlink_closes_decision(self) -> None:
        linked = make_linked_decision()
        closing = make_unlink_entry()
        unlinked = unlink_decision_from_review(linked, closing)
        assert unlinked.status == "unlinked"
        assert unlinked.revision == 2
        assert isinstance(unlinked.history, tuple)
        assert len(unlinked.history) == 2
        assert unlinked.history[1] is closing
        assert unlinked.history[0] is linked.history[0]

    def test_original_decision_unchanged(self) -> None:
        linked = make_linked_decision()
        original_history = linked.history
        unlink_decision_from_review(linked, make_unlink_entry())
        assert linked.status == "linked"
        assert linked.revision == 1
        assert linked.history == original_history
        assert len(linked.history) == 1

    def test_second_unlink_refused(self) -> None:
        linked = make_linked_decision()
        unlinked = unlink_decision_from_review(linked, make_unlink_entry())
        with pytest.raises(ValueError):
            unlink_decision_from_review(
                unlinked, make_unlink_entry(review_id="rev-unlink-2")
            )

    def test_unlink_wrong_target_refused(self) -> None:
        linked = make_linked_decision()
        closing = make_unlink_entry(link_decision_id="ld-other")
        with pytest.raises(ValueError):
            unlink_decision_from_review(linked, closing)

    def test_unlink_wrong_decision_lineage_refused(self) -> None:
        linked = make_linked_decision()
        closing = make_unlink_entry(prior=2, resulting=3)
        with pytest.raises(ValueError):
            unlink_decision_from_review(linked, closing)

    def test_unlink_requires_review_entry(self) -> None:
        linked = make_linked_decision()
        with pytest.raises(ValueError):
            unlink_decision_from_review(linked, "not-an-entry")

    def test_unlink_requires_link_decision(self) -> None:
        with pytest.raises(ValueError):
            unlink_decision_from_review("not-a-decision", make_unlink_entry())

    def test_extra_entry_beyond_terminal_rejected(self) -> None:
        linked = make_linked_decision()
        unlinked = unlink_decision_from_review(linked, make_unlink_entry())
        with pytest.raises(ValueError):
            LinkDecision(
                link_decision_id=unlinked.link_decision_id,
                namespace=unlinked.namespace,
                claim_id=unlinked.claim_id,
                mention_id=unlinked.mention_id,
                entity_id=unlinked.entity_id,
                status="unlinked",
                history=unlinked.history + (make_unlink_entry(review_id="rev-3"),),
                revision=2,
            )

    def test_unlinked_state_mismatch_rejected(self) -> None:
        linked = make_linked_decision()
        closing = make_unlink_entry()
        with pytest.raises(ValueError):
            LinkDecision(
                link_decision_id=linked.link_decision_id,
                namespace=linked.namespace,
                claim_id=linked.claim_id,
                mention_id=linked.mention_id,
                entity_id=linked.entity_id,
                status="unlinked",
                history=(linked.history[0], closing),
                revision=1,
            )

    def test_receipt_evidence_and_reviewer_preserved(self) -> None:
        linked = make_linked_decision()
        unlinked = unlink_decision_from_review(linked, make_unlink_entry())
        assert unlinked.history[0].reviewer == "alice"
        assert unlinked.history[0].evidence == ("ev-1",)
        assert unlinked.history[1].reviewer == "bob"
        assert unlinked.history[1].evidence == ("ev-2",)

    def test_mixed_counter_lineage_accepted(self) -> None:
        entry = make_opening_entry(prior=13, resulting=14)
        decision = link_decision_from_review(
            link_decision_id=LINK_DECISION_ID,
            namespace=NAMESPACE,
            claim_id=CLAIM_ID,
            entry=entry,
        )
        unlinked = unlink_decision_from_review(decision, make_unlink_entry())
        assert unlinked.history[0].resulting_revision == 14
        assert unlinked.history[1].prior_revision == 1
        assert unlinked.history[1].resulting_revision == 2
        assert unlinked.revision == 2


@pytest.mark.parametrize("field,value", [("status", []), ("status", {}), ("entity_id", "other"), ("mention_id", "other")])
def test_constructor_refuses_unhashable_status_and_substituted_targets(field,value):
    from dataclasses import replace
    with pytest.raises(ValueError):
        replace(make_linked_decision(), **{field:value})


def test_claim_revision_one_is_a_valid_opening_and_receipt_roundtrip_preserves_counters():
    from menhir.domain.document_claim_codec import review_entry_bytes, review_entry_from_bytes
    entry = make_opening_entry(prior=1,resulting=2)
    decision = link_decision_from_review(link_decision_id=LINK_DECISION_ID, namespace=NAMESPACE,claim_id=CLAIM_ID,entry=entry)
    closed = unlink_decision_from_review(decision,make_unlink_entry())
    assert tuple(review_entry_from_bytes(review_entry_bytes(r)) for r in closed.history) == closed.history
    assert decision.revision == 1 and closed.revision == 2
