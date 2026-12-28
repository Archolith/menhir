"""S2.1.3-F02 and S2.1.3-F03: split claim parts regroup by overlap, and the tie reason counts
only the interpretations tied at the modal count.
"""

from __future__ import annotations

from itertools import permutations

from menhir.services.typed_scalar_perception import TypedScalarProposal, gate_typed_scalars

EPISODE = "11111111-1111-1111-1111-111111111111"


def proposal(*, span, value=3, kind="count", unit="", attribute="animals",
             operation="absolute"):
    quote = "c" * (span[1] - span[0])
    return TypedScalarProposal(
        subject_text="user", attribute=attribute, scope="", value_kind=kind, unit=unit,
        operation=operation, value=value, stated_span=quote, episode_uuid=EPISODE,
        span_start=span[0], span_end=span[1],
    )


def status(span=(5, 25)):
    return proposal(span=span, value="open", kind="status", attribute="status")


def normalized(decisions):
    return sorted(
        (d.proposal.span_start, d.proposal.span_end, d.proposal.value)
        for d in decisions if d.committed
    )


def test_disjoint_claims_bridged_by_a_status_both_commit():
    samples = [
        [proposal(span=(0, 10), value=3), proposal(span=(20, 30), value=4)],
        [proposal(span=(0, 10), value=3), proposal(span=(20, 30), value=4), status()],
    ]
    for resolve_bridges in (False, True):
        this_run = gate_typed_scalars(
            samples, align_spans=True, resolve_bridges=resolve_bridges)
        assert normalized(this_run) == [(0, 10, 3), (20, 30, 4)]


def test_counting_v2_bridge_with_another_attribute_keeps_disjoint_claims_apart():
    samples = [
        [proposal(span=(0, 10), value=3), proposal(span=(20, 30), value=4)],
        [proposal(span=(0, 10), value=3), proposal(span=(20, 30), value=4), status()],
    ]
    out = gate_typed_scalars(samples, align_spans=True, counting_v2=True)
    assert normalized(out) == [(0, 10, 3), (20, 30, 4)]


def test_one_sample_reading_twice_within_one_kind_still_does_not_commit():
    samples = [
        [proposal(span=(0, 10), value=3), proposal(span=(5, 15), value=4)],
        [proposal(span=(0, 15), value=3), status()],
    ]
    out = gate_typed_scalars(samples, align_spans=True)
    assert normalized(out) == []


def test_committed_claims_are_independent_of_sample_order():
    base = [
        [proposal(span=(0, 10), value=3), proposal(span=(20, 30), value=4)],
        [proposal(span=(0, 10), value=3), proposal(span=(20, 30), value=4), status()],
        [proposal(span=(0, 10), value=3), proposal(span=(20, 30), value=4)],
    ]
    results = {
        tuple(normalized(gate_typed_scalars([base[i] for i in order], align_spans=True)))
        for order in permutations(range(len(base)))
    }
    assert results == {((0, 10, 3), (20, 30, 4))}


def test_tie_reason_counts_only_interpretations_at_the_modal_count():
    samples = [
        [proposal(span=(0, 10), value=value)]
        for value in (3, 3, 4, 4, 5)
    ]
    out = gate_typed_scalars(samples, align_spans=True, threshold=0.4)
    assert len(out) == 1
    assert not out[0].committed
    assert "tie: 2 interpretations" in out[0].reason
