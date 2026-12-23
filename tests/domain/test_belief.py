from menhir.domain.belief import (
    BeliefCandidate,
    BeliefCandidateType,
    BeliefEvidence,
    BeliefHead,
    BeliefScorer,
    EvidencePolarity,
    EvidenceSignal,
    RecallBucket,
)


def test_belief_scorer_preserves_superseded_patch_belief() -> None:
    scorer = BeliefScorer()
    patch_fixed = BeliefCandidate(
        id="belief_patch_fixed",
        statement="The CE willow patch fixed the original texture-cache crash.",
        candidate_type=BeliefCandidateType.FIX,
        touched_entities=("CE_Willow_TextureCache.xml", "TreeWillowLeaflessImmature"),
    )

    after_patch_evidence = [
        BeliefEvidence(
            EvidenceSignal.FILE_CHANGED,
            note="CE willow patch was added to the working tree.",
        ),
        BeliefEvidence(
            EvidenceSignal.TEST_PASSED,
            note="The original crash appeared resolved after the patch.",
        ),
    ]
    after_load_order_evidence = [
        *after_patch_evidence,
        BeliefEvidence(
            EvidenceSignal.LATER_CONTRADICTED,
            EvidencePolarity.CONTRADICTS,
            note="A later compatibility/load-order failure appeared after the patch.",
        ),
    ]

    after_patch_score = scorer.score(patch_fixed, after_patch_evidence)
    after_load_order_score = scorer.score(patch_fixed, after_load_order_evidence)

    assert after_patch_score.probability > 0.75
    assert after_load_order_score.probability < after_patch_score.probability
    assert after_load_order_score.contradiction > 0
    assert after_load_order_score.bucket == RecallBucket.CONFLICT_SET
    assert any("load-order" in reason for reason in after_load_order_score.rationale)


def test_belief_scorer_ranks_later_load_order_cause_above_old_patch_fix() -> None:
    scorer = BeliefScorer()
    patch_fixed = BeliefCandidate(
        id="belief_patch_fixed",
        statement="The CE willow patch fixed the crash.",
        candidate_type=BeliefCandidateType.FIX,
    )
    load_order_cause = BeliefCandidate(
        id="belief_load_order_cause",
        statement="Load order caused the remaining compatibility issue.",
        candidate_type=BeliefCandidateType.CAUSE,
    )

    ranked = scorer.rank(
        [patch_fixed, load_order_cause],
        {
            "belief_patch_fixed": [
                BeliefEvidence(EvidenceSignal.TEST_PASSED),
                BeliefEvidence(EvidenceSignal.LATER_CONTRADICTED, EvidencePolarity.CONTRADICTS),
            ],
            "belief_load_order_cause": [
                BeliefEvidence(EvidenceSignal.OBSERVED_ERROR, note="Compatibility/load-order error observed."),
                BeliefEvidence(EvidenceSignal.LATER_CONFIRMED, note="Load-order fix resolved the issue."),
                BeliefEvidence(EvidenceSignal.SOURCE_IS_LOG),
            ],
        },
    )

    assert ranked[0].candidate.id == "belief_load_order_cause"
    assert ranked[0].probability > ranked[1].probability
    assert ranked[0].bucket == RecallBucket.SAFE_TO_ASSERT


def test_belief_heads_keep_current_truth_and_supersession_separate() -> None:
    scorer = BeliefScorer()
    patch_fully_fixed_issue = BeliefCandidate(
        id="belief_patch_fully_fixed_issue",
        statement="The CE willow patch fully fixed the issue.",
        candidate_type=BeliefCandidateType.FIX,
    )

    current_score = scorer.score(
        patch_fully_fixed_issue,
        [
            BeliefEvidence(EvidenceSignal.IS_EXPIRED, EvidencePolarity.CONTRADICTS),
            BeliefEvidence(EvidenceSignal.LATER_CONTRADICTED, EvidencePolarity.CONTRADICTS),
        ],
        head=BeliefHead.CURRENT,
    )
    superseded_score = scorer.score(
        patch_fully_fixed_issue,
        [
            BeliefEvidence(EvidenceSignal.IS_EXPIRED),
            BeliefEvidence(EvidenceSignal.LATER_CONTRADICTED),
        ],
        head=BeliefHead.SUPERSEDED,
    )

    assert current_score.head == BeliefHead.CURRENT
    assert superseded_score.head == BeliefHead.SUPERSEDED
    assert current_score.probability < 0.5
    assert current_score.bucket == RecallBucket.DO_NOT_ASSERT
    assert superseded_score.probability > 0.85
    assert superseded_score.bucket == RecallBucket.DO_NOT_ASSERT


def test_recall_packet_groups_scores_by_assertion_policy() -> None:
    scorer = BeliefScorer()
    load_order_cause = BeliefCandidate(
        id="belief_load_order_cause",
        statement="Load order caused the remaining compatibility issue.",
        candidate_type=BeliefCandidateType.CAUSE,
    )
    patch_fixed = BeliefCandidate(
        id="belief_patch_fixed",
        statement="The CE willow patch fixed the crash.",
        candidate_type=BeliefCandidateType.FIX,
    )
    stale_fact = BeliefCandidate(
        id="belief_old_patch_fully_fixed",
        statement="The CE willow patch fully fixed all issues.",
        candidate_type=BeliefCandidateType.FIX,
    )

    packet = scorer.build_recall_packet(
        [
            scorer.score(
                load_order_cause,
                [
                    BeliefEvidence(EvidenceSignal.LATER_CONFIRMED),
                    BeliefEvidence(EvidenceSignal.SOURCE_IS_LOG),
                ],
            ),
            scorer.score(
                patch_fixed,
                [
                    BeliefEvidence(EvidenceSignal.TEST_PASSED),
                    BeliefEvidence(EvidenceSignal.LATER_CONTRADICTED, EvidencePolarity.CONTRADICTS),
                ],
            ),
            scorer.score(
                stale_fact,
                [
                    BeliefEvidence(EvidenceSignal.IS_EXPIRED),
                    BeliefEvidence(EvidenceSignal.LATER_CONTRADICTED),
                ],
                head=BeliefHead.SUPERSEDED,
            ),
        ]
    )

    assert [score.candidate.id for score in packet.safe_to_assert] == ["belief_load_order_cause"]
    assert [score.candidate.id for score in packet.conflict_set] == ["belief_patch_fixed"]
    assert [score.candidate.id for score in packet.do_not_assert] == ["belief_old_patch_fully_fixed"]


def test_belief_scorer_saturates_instead_of_overflowing_on_extreme_evidence() -> None:
    # Boundary probe for the sigmoid: |log_odds| beyond exp()'s ~709 overflow
    # threshold must saturate to 0/1, not raise OverflowError.
    scorer = BeliefScorer(signal_weights={EvidenceSignal.IS_EXPIRED: 800.0})
    candidate = BeliefCandidate(
        id="belief_extreme_evidence",
        statement="The CE willow patch fixed the crash.",
        candidate_type=BeliefCandidateType.FIX,
    )

    contradicted = scorer.score(
        candidate,
        [
            BeliefEvidence(
                EvidenceSignal.IS_EXPIRED,
                EvidencePolarity.CONTRADICTS,
                note="Terminal contradiction evidence drives log_odds to -800.",
            )
        ],
    )
    assert contradicted.probability < 1e-300

    supported = scorer.score(
        candidate,
        [
            BeliefEvidence(
                EvidenceSignal.IS_EXPIRED,
                note="Terminal support evidence drives log_odds to +800.",
            )
        ],
    )
    assert supported.probability >= 1 - 1e-12


def test_belief_evidence_rejects_nan_inf_and_negative_strength() -> None:
    """S4.1.7 F02: NaN/Inf/negative strength must raise instead of saturating to SAFE_TO_ASSERT."""
    import pytest

    for bad in (float("nan"), float("inf"), float("-inf"), -0.1):
        with pytest.raises(ValueError, match="strength"):
            BeliefEvidence(EvidenceSignal.TEST_PASSED, strength=bad)


def test_belief_scorer_empty_weights_and_defensive_copy() -> None:
    """S4.1.7 F04/F07: empty signal_weights stays empty and caller dict mutations do not leak."""
    candidate = BeliefCandidate(id="c1", statement="s", candidate_type=BeliefCandidateType.FIX)
    empty_scorer = BeliefScorer(signal_weights={})
    res = empty_scorer.score(candidate, [BeliefEvidence(EvidenceSignal.LATER_CONFIRMED)])
    assert res.probability == 0.5
    assert res.support == 0.0

    weights = {EvidenceSignal.TEST_PASSED: 1.0}
    scorer = BeliefScorer(signal_weights=weights)
    weights[EvidenceSignal.TEST_PASSED] = 10.0
    after = scorer.score(candidate, [BeliefEvidence(EvidenceSignal.TEST_PASSED)])
    assert after.support == 1.0


def test_superseded_head_mid_probability_is_do_not_assert() -> None:
    """S4.1.7 F05: SUPERSEDED head at p=0.60 must return DO_NOT_ASSERT, not MENTION_WITH_UNCERTAINTY."""
    bucket = BeliefScorer.classify(
        head=BeliefHead.SUPERSEDED, probability=0.60, support=0.4, contradiction=0.0
    )
    assert bucket is RecallBucket.DO_NOT_ASSERT


def test_build_recall_packet_preserves_r3_buckets() -> None:
    """S4.1.7 F03: build_recall_packet must not drop HISTORICAL_ONLY/ANERGIC_CURRENT/BLOCKED."""
    from menhir.domain.belief import BeliefScore

    c = BeliefCandidate(id="c1", statement="s", candidate_type=BeliefCandidateType.FIX)
    scores = [
        BeliefScore(c, BeliefHead.CURRENT, 0.7, 0.7, 0.0, 1, RecallBucket.HISTORICAL_ONLY),
        BeliefScore(c, BeliefHead.CURRENT, 0.8, 0.8, 0.0, 1, RecallBucket.ANERGIC_CURRENT),
        BeliefScore(c, BeliefHead.CURRENT, 0.2, 0.0, 0.5, 1, RecallBucket.BLOCKED),
    ]
    packet = BeliefScorer().build_recall_packet(scores)
    assert len(packet.historical_only) == 1
    assert len(packet.anergic_current) == 1
    assert len(packet.blocked) == 1
