"""K-sample consistency gate entry point: commit decisions per source claim.

Part of menhir.services.typed_scalar_rules; re-exported by that facade.
"""

from __future__ import annotations

from collections import (
    Counter,
    defaultdict,
)
from dataclasses import replace

from menhir.domain.assertion_operations import is_counting_occurrence
from menhir.services.typed_scalar_rules_gate import (
    TS_VETO_COMMIT,
    TS_VETO_SELF_CONSISTENCY,
    TS_VETO_TIE,
    TS_VETO_UNGROUNDED,
    _validate_threshold,
    _VOTE_ABSENT,
    _VOTE_CONFLICTED,
    TypedScalarDecision,
    _interpretation_label,
    _reconciled_identity,
    _claim_groups,
    _canonical_aligned_proposal,
)
from menhir.services.typed_scalar_rules_proposal import TypedScalarProposal
from menhir.services.typed_scalar_rules_source import _canon_attribute


def gate_typed_scalars(
    samples: list[list[TypedScalarProposal]], *, threshold: float = 1.0,
    reconcile_attribute: bool = False, reconcile_scope: bool = False,
    reconcile_subject: bool = False, canonical_self: bool = False,
    align_spans: bool = False, counting_v2: bool = False, resolve_bridges: bool = False,
) -> list[TypedScalarDecision]:
    """SOURCE-CLAIM-FIRST k-sample consistency gate. For each distinct `source_key` seen across the k
    proposal samples, commit ONE interpretation only if it is concentrated:

      1. GROUP by `source_key` (the binding-stable claim locator), so unrelated unbound proposals â€”
         e.g. two episodes each stating a different subject owns 2 cats â€” stay separate claims and are
         never collapsed before C.4.3 resolves identity.
      2. Within a source claim, each sample casts AT MOST ONE vote for its `interpretation_label`
         (subject + slot + operation + value + when). A sample that read the claim TWO different ways
         is internally conflicted and casts NO vote (`_VOTE_CONFLICTED`); a sample that did not
         perceive the claim at all is `_VOTE_ABSENT`. Neither can win, but both remain in the
         denominator â€” the denominator is always the configured `k`, so omissions and conflicts count
         AGAINST agreement rather than vanishing from it.
      3. `agreement` = (votes for the modal real interpretation) / k. Commit iff `agreement >=
         threshold` (default 1.0 = unanimous). Sentinels are excluded from being the winner but not
         from `k`.
      4. Defense-in-depth: never commit a winner without a located source span (C.4.1 already
         guarantees this, so it should not fire â€” but it fails closed if a caller injects proposals
         directly).

    Returns one `TypedScalarDecision` per source claim (first-seen order, deterministic), each with
    its full vote distribution so abstention is observable. Committed decisions carry the
    representative `proposal` for C.4.3; nothing is persisted or bound here. Pure and deterministic.

    Commits ONLY a UNIQUE modal interpretation: if two interpretations share the top real count, the
    winner is ambiguous and the claim abstains (`TS_VETO_TIE`) even if that count meets `threshold` â€”
    a 2-2 split must never resolve to whichever the sort happened to place first. `threshold` is
    validated to (0, 1] up front so a NaN/zero/negative value cannot fail open.

    TWO EXPLICIT RELAXATIONS default off at this pure boundary. The production perception service
    always requests conservative span grounding; the free-text identity reconciliations remain
    configured separately. Both address the same measured defect: on the LME panel the model emits
    the asked value in ~100% of namespace-trials and all k samples emit it in ~81%, but only 23%
    commit. Much of that loss is DISAGREEMENT ABOUT THE KEY rather than about the value.

    CORRECTION -- an earlier revision of this docstring claimed lowering `threshold` recovered
    nothing. That was a measurement error: the sweep used 0.67, and 2/3 = 0.6666... is strictly less
    than 0.67, so a 2-of-3 majority could never clear it and every configuration scored identically.
    Re-measured at exactly 2/3 on the same frozen panel, recovery of the asked value is:

                        threshold 1.0   threshold 2/3
        both off                   23              51
        reconcile_attribute        34              72
        align_spans                33              54
        both                       45              74

    So the unanimity requirement is the LARGEST single lever, larger than either relaxation, and the
    two are complementary rather than alternatives. It is not free: commits rise 64 -> 298 while the
    share matching the benchmark's labelled current value falls 41% -> 32%, and slots holding two
    contradictory values in one pass rise 22 -> 68. `threshold` is a validated caller argument,
    supplied by `personal_memory_scalar_threshold` (default 2/3; see docs/agreement-settings.md).

      * `reconcile_attribute` â€” drop the free-text attribute NAME from the vote and choose it after
        grouping (`_reconciled_attribute`). Samples routinely agree on subject/slot/value/when and
        disagree only on what to call the attribute. Replayed on the frozen panel: 23 -> 34 of 100.
      * `align_spans` â€” group claims by common span intersection instead of exact `source_key`, so a
        one-character difference in the quoted span is no longer two separate single-vote claims.
        Replayed: 23 -> 33 of 100; with both, 45 of 100.
        The committed span is the exact common source substring, independent of sample order.
        Re-perception with a materially different set of quote boundaries can still select a
        different substring, so callers must retain normal namespace reset/idempotency discipline."""
    _validate_threshold(threshold)
    k = len(samples)
    if k == 0:
        return []

    # Partition into claim groups, then index each group as a per-sample SET of distinct
    # interpretation labels. rep maps (group index, label) -> every proposal that read it, first-seen
    # first, so the committed representative is deterministic regardless of value type (37 vs 37.0
    # normalize equal) and attribute reconciliation has the full candidate set to choose from.
    groups = _claim_groups(samples, align_spans=align_spans, split_by_attribute=counting_v2,
                           resolve_bridges=resolve_bridges)
    # The identity fields dropped from the vote, in label order, reconciled together afterwards.
    reconciled_fields = tuple(field for field, enabled in (
        ("subject_text", reconcile_subject),
        ("attribute", reconcile_attribute),
        ("scope", reconcile_scope),
    ) if enabled)
    per_source: list[list[set[str]]] = [[set() for _ in range(k)] for _ in groups]
    rep: dict[tuple[int, str], list[TypedScalarProposal]] = defaultdict(list)
    for gi, members in enumerate(groups):
        for si, p in members:
            label = _interpretation_label(
                p,
                include_attribute=not reconcile_attribute,
                include_scope=not reconcile_scope,
                include_subject=not reconcile_subject,
                canonical_self=canonical_self,
            )
            per_source[gi][si].add(label)
            rep[(gi, label)].append(p)

    decisions: list[TypedScalarDecision] = []
    for gi, members in enumerate(groups):
        sk = members[0][1].source_key
        votes: list[str] = []
        for interps in per_source[gi]:
            if len(interps) == 0:
                votes.append(_VOTE_ABSENT)
            elif len(interps) == 1:
                votes.append(next(iter(interps)))
            else:
                votes.append(_VOTE_CONFLICTED)  # >=2 readings in one sample -> no clean vote
        dist = Counter(votes)

        # the winner is the top REAL interpretation (sentinels can dilute but never win).
        real = [(lbl, c) for lbl, c in dist.most_common() if lbl not in (_VOTE_ABSENT, _VOTE_CONFLICTED)]
        top_label, top_n = (real[0] if real else (None, 0))
        agreement = top_n / k

        if top_label is None or agreement < threshold:
            decisions.append(TypedScalarDecision(
                source_key=sk, committed=False,
                reason=f"scattered: modal interpretation holds {top_n}/{k} (threshold {threshold})",
                veto=TS_VETO_SELF_CONSISTENCY, agreement=agreement, k=k, distribution=dict(dist),
            ))
            continue

        # unique-winner guard: a tie at the modal count has no unambiguous interpretation, so abstain
        # even when that count meets threshold (a 2-2 split at threshold=0.5 must NOT commit whichever
        # the sort ordered first). Only reached when agreement >= threshold, so it never masks scatter.
        tied = sum(1 for _, count in real if count == top_n)
        if len(real) >= 2 and real[1][1] == top_n:
            decisions.append(TypedScalarDecision(
                source_key=sk, committed=False,
                reason=f"tie: {tied} interpretations share the modal {top_n}/{k}",
                veto=TS_VETO_TIE, agreement=agreement, k=k, distribution=dict(dist),
            ))
            continue

        # All winners read the claim identically on every voted field; when `attribute` was excluded
        # from that vote they may still differ on the NAME, so reconcile it and commit the proposal
        # that actually carries the winning name -- its slot_key must stay internally coherent.
        candidates = rep[(gi, top_label)]
        proposal = candidates[0]
        if reconciled_fields:
            winning = _reconciled_identity(candidates, reconciled_fields)
            proposal = next(
                p for p in candidates
                if tuple(str(getattr(p, f)) for f in reconciled_fields) == winning
            )
        if align_spans:
            proposal = _canonical_aligned_proposal(proposal, candidates)
            # Each sample kept a source-time prefix because ITS quote had the cue; the aligned quote
            # may not, so re-ground the name against the quote committed (#519: current_x vs x).
            proposal = replace(
                proposal, attribute=_canon_attribute(proposal.attribute, proposal.stated_span))
        if is_counting_occurrence(proposal.operation):
            levels = Counter(c.importance for c in candidates)
            rank = {"tracked": 2, "notable": 1, "routine": 0}
            best = max(levels, key=lambda lv: (levels[lv], rank.get(lv, -1)))
            modal: dict[str, str] = {}
            for fname in ("count_object", "count_item", "count_action"):
                vals = Counter(v for v in (getattr(c, fname) for c in candidates) if v)
                # Counter preserves first-insertion order and max() keeps the first max,
                # so ties break by first appearance in sample order.
                modal[fname] = max(vals, key=lambda v: vals[v]) if vals else ""
            proposal = replace(proposal, importance=best, **modal)
        # Under span alignment the proposal is grounded to the deterministic common source span, so
        # the durable identity is independent of which sample happened to be seen first.
        sk = proposal.source_key

        if proposal.span_start < 0 or proposal.span_end < 0:  # defense-in-depth (C.4.1 guarantees >=0)
            decisions.append(TypedScalarDecision(
                source_key=sk, committed=False,
                reason="ungrounded: winning interpretation has no located source span",
                veto=TS_VETO_UNGROUNDED, agreement=agreement, k=k, distribution=dict(dist),
            ))
            continue

        decisions.append(TypedScalarDecision(
            source_key=sk, committed=True,
            reason="unanimous" if agreement >= 1.0 else f"concentrated {agreement:.2f}",
            veto=TS_VETO_COMMIT, agreement=agreement, k=k, distribution=dict(dist),
            proposal=proposal,
        ))
    return decisions
