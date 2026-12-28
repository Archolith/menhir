"""K-sample gate decision types, claim grouping, and reconciliation.

Part of menhir.services.typed_scalar_rules; re-exported by that facade.
"""

from __future__ import annotations

import math
import re
from collections import (
    Counter,
    defaultdict,
)
from dataclasses import (
    dataclass,
    replace,
)
from typing import Any

from menhir.services.typed_scalar_rules_binding import (
    SELF_SUBJECT_DISPLAY,
    _is_self_reference,
)
from menhir.services.typed_scalar_rules_proposal import TypedScalarProposal


# ---------------------------------------------------------------------------- (2) k-sample gate

#: perception proposals are LLM-derived, so a committed typed-scalar decision is 'agent' tier — the
#: lowest, advisory tier. Higher tiers (user/manual/trusted_tool) come from other paths, NEVER from
#: probabilistic extraction. C.4.3 stamps this onto the persisted :TypedAssertion; the fold's
#: effective-tier is still the weakest required contributor at read time (C.2), never trusted here.
PERCEPTION_EVIDENCE_TIER = "agent"

#: structured veto labels (telemetry), mirroring `perception.VETO_*`: which guard produced a decision.
TS_VETO_COMMIT = "commit"
TS_VETO_SELF_CONSISTENCY = "self_consistency"   # no single interpretation reached the threshold
TS_VETO_TIE = "tie"                             # two interpretations share the modal count (no unique winner)
TS_VETO_UNGROUNDED = "ungrounded"               # defense-in-depth: winner lacks a located span


def _validate_threshold(threshold: float) -> None:
    """A commit threshold must be a real fraction in (0, 1]. Reject bool, non-finite (NaN/inf), and
    out-of-range values EXPLICITLY rather than letting them fail open: `agreement < NaN` is always
    False, so an unchecked NaN/zero/negative threshold would commit a scattered claim. Fail closed."""
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
        raise ValueError(f"threshold must be a real number in (0, 1], got {threshold!r}")
    if not math.isfinite(threshold) or not (0.0 < threshold <= 1.0):
        raise ValueError(f"threshold must be finite and in (0, 1], got {threshold!r}")

#: vote sentinels — a sample that did NOT cast a single clean vote for a source claim. Both stay in
#: the denominator (k) but can never WIN, so they can only push a claim toward abstention. They are
#: control-prefixed so a real interpretation label can never collide with them.
_VOTE_ABSENT = "\x00absent"          # the sample did not perceive this source claim at all
_VOTE_CONFLICTED = "\x00conflicted"  # the sample emitted >=2 DIFFERENT interpretations of it


@dataclass(frozen=True)
class TypedScalarDecision:
    """Committed-or-abstained verdict for ONE source claim (`source_key`), with the full
    deterministic vote trail so abstention is observable (never a silent skip). `proposal` is the
    representative interpretation when committed — it carries the typed value, located span, episode
    provenance, and raw subject_text that C.4.3 binding + persistence consume; None on an abstention.
    No persistence happens here."""

    source_key: str
    committed: bool
    reason: str
    veto: str
    agreement: float
    k: int
    distribution: dict[str, int]
    proposal: TypedScalarProposal | None = None
    evidence_tier: str = PERCEPTION_EVIDENCE_TIER


def _interpretation_label(
    p: TypedScalarProposal, *, include_attribute: bool = True,
    include_scope: bool = True, include_subject: bool = True,
    canonical_self: bool = False,
) -> str:
    """The vote key WITHIN a source claim: the fully-interpreted reading, independent of source
    LOCATION (that is the `source_key`) but INCLUDING subject and effective world-time. Two samples
    agree only if they read the SAME subject, slot, operation, value, AND when â€” agreement on a value
    with a different date is NOT agreement on the same assertion. subject_text is normalized here
    (strip+lower) purely for the vote; the representative proposal keeps its raw subject_text for
    C.4.3 binding. Joined with a control separator so free-text subject_text cannot forge a field
    boundary.

    The three IDENTITY fields -- subject, attribute, scope -- can each be dropped from the vote and
    reconciled after grouping (see `gate_typed_scalars`). They are separable switches because they
    carry different risk, but they describe ONE defect: the model distributes a fact's identity
    across them in whatever order it likes. Read the residual gate losses and the same span comes
    back decomposed three ways --

        attr='watched'            scope='last_3_months'
        attr='watched'            scope='mcu_films'
        attr='mcus_watched_count' scope=''

    -- with subject, value, unit, operation, `when` and the span itself identical. Exact-matching
    each field independently turns one agreed fact into three single-vote claims. Measured on the
    LME panel: the attribute name ALONE vetoed ~11% of trials where all k samples emitted the asked
    value against the same episode; scope accounts for most of what survives that.

    `canonical_self` folds first-person subjects to `SELF_SUBJECT_DISPLAY` via the same
    `_is_self_reference` predicate the BINDER uses. Without it the vote key contradicts the binder:
    two samples that both correctly identify the self, one writing "I" and one writing "user", are
    counted as disagreeing about the subject even though binding resolves them to one entity.

    value_kind / unit / operation / when are never dropped -- they come from constrained
    vocabularies where disagreement is a genuine difference of reading, and dropping them measured
    worth ~0-2% each. `operation` in particular MUST stay: "I've added 25 postcards" (delta) and "I
    have 25 postcards" (absolute) fold into completely different Views."""
    subject = p.subject_text.strip().lower()
    if canonical_self and _is_self_reference(subject):
        subject = SELF_SUBJECT_DISPLAY
    fields = []
    if include_subject:
        fields.append(subject)
    if include_attribute:
        fields.append(p.attribute)
    if include_scope:
        fields.append(p.scope)
    fields.extend((
        p.value_kind, p.unit, p.operation,
        p.normalized_value,
        p.when or "",
    ))
    return "\x1f".join(fields)


def _clean_count_text(raw: Any) -> str:
    """Occurrence object/item/action: str only, whitespace-collapsed, capped at 120 chars."""
    if not isinstance(raw, str):
        return ""
    return " ".join(raw.split())[:120]

def _reconciled_identity(
    members: "list[TypedScalarProposal]", fields: "tuple[str, ...]",
) -> "tuple[str, ...]":
    """Pick ONE value for each of `fields` for a group of proposals that agreed on everything else.

    Votes on the field COMBINATION rather than each field independently, because the fields are not
    independent: `attr='watched' scope='mcu_films'` and `attr='mcus_watched_count' scope=''` are two
    spellings of one slot, and choosing the modal attribute and the modal scope separately can
    synthesize a pair (`mcus_watched_count` + `mcu_films`) that NO sample proposed. Voting on the
    tuple also guarantees a representative proposal carrying the winning combination exists, which
    keeps `slot_key` internally coherent.

    Modal first â€” if two of three samples said `postcard_count`, that is the reading. Ties break to
    the LONGEST combination, then lexicographically. Length is a deliberate bias toward specificity:
    when samples split 1-1-1 between `count`, `postcard_count`, and `zebra_count`, all three are
    truthful but `count` is a strictly worse ScalarStateView slot -- it collides with every other
    tally the subject owns. Both tie-breaks are pure functions of the candidate SET, never of sample
    order, so the chosen slot cannot change when the same samples arrive in a different sequence."""
    votes = Counter(tuple(str(getattr(p, f)) for f in fields) for p in members)
    top = max(votes.values())
    return sorted(
        (combo for combo, n in votes.items() if n == top),
        key=lambda c: (-sum(len(v) for v in c), c),
    )[0]


def _reconciled_attribute(members: "list[TypedScalarProposal]") -> str:
    """Attribute-only reconciliation. Retained as the published single-field entry point; the
    behaviour is `_reconciled_identity` restricted to one field."""
    return _reconciled_identity(members, ("attribute",))[0]


def _overlap_components(
    flat: "list[tuple[int, TypedScalarProposal]]", idxs: list[int],
) -> list[list[int]]:
    """Connected components of `idxs` under span overlap between DIFFERENT samples, in first-seen
    order. A sample never overlaps itself into one claim."""
    edges: dict[int, set[int]] = defaultdict(set)
    for a in idxs:
        sa, pa = flat[a]
        for b in idxs:
            if b <= a:
                continue
            sb, pb = flat[b]
            if sa == sb:
                continue
            if pa.span_start < pb.span_end and pb.span_start < pa.span_end:
                edges[a].add(b)
                edges[b].add(a)
    seen: set[int] = set()
    components: list[list[int]] = []
    for start in idxs:
        if start in seen:
            continue
        stack, component = [start], []
        seen.add(start)
        while stack:
            cur = stack.pop()
            component.append(cur)
            for nb in edges.get(cur, ()):
                if nb not in seen:
                    seen.add(nb)
                    stack.append(nb)
        components.append(component)
    return components


def _drop_bridges(
    flat: "list[tuple[int, TypedScalarProposal]]", part: list[int],
) -> list[list[int]]:
    """Split an ambiguous overlap component by setting aside its widest BRIDGE, repeatedly.

    A bridge is a proposal that overlaps two or more proposals of ONE other sample: it cannot say
    which of them it votes for, so it votes for none. Removing it only splits the component, and
    every resulting part still faces the unchanged one-per-sample and common-span checks, so this
    never forms a group those checks would refuse. Widest first, because a long quote that spans
    several narrow ones is the least specific reading. Bridges tied on (width, start, end) are set
    aside together: picking one by sample position would make the result depend on sample order.
    Removed bridges fall through as singletons."""
    if len({flat[i][0] for i in part}) == len(part):
        return [part]

    def _overlap(a: int, b: int) -> bool:
        pa, pb = flat[a][1], flat[b][1]
        return pa.span_start < pb.span_end and pb.span_start < pa.span_end

    bridges = []
    for i in part:
        hits: Counter[int] = Counter(flat[j][0] for j in part
                                     if flat[j][0] != flat[i][0] and _overlap(i, j))
        if any(n >= 2 for n in hits.values()):
            bridges.append(i)
    if not bridges:
        return [part]  # ambiguous without a bridge: left to the caller's fail-closed checks
    def _rank(i: int) -> tuple[int, int, int]:
        p = flat[i][1]
        return (-(p.span_end - p.span_start), p.span_start, p.span_end)

    widest = min(_rank(i) for i in bridges)
    rest = [i for i in part if not (i in bridges and _rank(i) == widest)]
    return [sub for comp in _overlap_components(flat, rest) if len(comp) >= 2
            for sub in _drop_bridges(flat, comp)]


def _claim_groups(
    samples: "list[list[TypedScalarProposal]]", *, align_spans: bool,
    split_by_attribute: bool = False, resolve_bridges: bool = False,
) -> "list[list[tuple[int, TypedScalarProposal]]]":
    """Partition the k samples' proposals into CLAIM groups, in deterministic first-seen order.

    Default (`align_spans=False`): group by exact `source_key`, the durable claim locator. Two
    samples that quoted the same fact with spans differing by one character are then two claims, each
    seen by one sample, and each vetoed for want of k votes.

    `align_spans=True`: group by same episode + a COMMON span intersection, at most one proposal per
    sample. Common intersection rather than chained pairwise overlap -- chaining drags
    non-overlapping A and C together through a long B that touches both. An ambiguous component
    (two proposals from ONE sample) is first split by claim kind, (value_kind, unit), because one
    sample often reads a span as both a status and an amount (#564); each split part is then re-split
    into its own overlap components, since a member of another kind may have been the only link
    between disjoint claims. Any part that is still ambiguous is left ungrouped, so the worst case
    is the status quo, never a wrong merge.
    Singletons pass through unchanged.

    `resolve_bridges=True` (counting match lane): an ambiguous component first sets aside its
    bridges (`_drop_bridges`), so one sample's list-wide quote no longer vetoes the item-level
    agreement the other samples reached."""
    flat = [(si, p) for si, sample in enumerate(samples) for p in sample]
    if not align_spans:
        order: list[str] = []
        by_key: dict[str, list[tuple[int, TypedScalarProposal]]] = {}
        for si, p in flat:
            if p.source_key not in by_key:
                by_key[p.source_key] = []
                order.append(p.source_key)
            by_key[p.source_key].append((si, p))
        return [by_key[k] for k in order]

    by_episode: dict[str, list[int]] = defaultdict(list)
    for i, (_si, p) in enumerate(flat):
        by_episode[p.episode_uuid].append(i)

    groups: list[list[tuple[int, TypedScalarProposal]]] = []
    grouped: set[int] = set()
    for _episode, idxs in by_episode.items():
        for component in _overlap_components(flat, idxs):
            if len(component) < 2:
                continue
            parts = [component]
            split = False
            ambiguous = len({flat[i][0] for i in component}) != len(component)
            if split_by_attribute and ambiguous:
                # v2 (F12): one sample read the span as two happenings. Split the component by
                # attribute so each reading is its own claim, instead of leaving all ungrouped.
                by_attr: dict[str, list[int]] = {}
                for i in component:
                    by_attr.setdefault(flat[i][1].attribute, []).append(i)
                if len(by_attr) > 1:
                    parts = [p for p in by_attr.values() if len(p) >= 2]
                    split = True
            elif ambiguous:
                # #564: one sample read the span as claims of different KINDS ("pre-approved" as a
                # status and "$350,000" as money). Split by (value_kind, unit), which the samples
                # agree on even when they name the attribute differently, so the other samples'
                # agreement on the amount still forms a group. A kind that one sample still read
                # twice stays ungrouped below, so the worst case remains the status quo.
                by_kind: dict[tuple[str, str], list[int]] = {}
                for i in component:
                    p = flat[i][1]
                    key = (str(p.value_kind).strip().lower(), str(p.unit or "").strip().lower())
                    by_kind.setdefault(key, []).append(i)
                if len(by_kind) > 1:
                    parts = [p for p in by_kind.values() if len(p) >= 2]
                    split = True
            if split:
                # Another kind may have been the only link; regroup each part by its own overlap.
                parts = [sub for part in parts for sub in _overlap_components(flat, part)
                         if len(sub) >= 2]
            if resolve_bridges:
                parts = [sub for part in parts for sub in _drop_bridges(flat, part)]
            for part in parts:
                spans = [(flat[i][1].span_start, flat[i][1].span_end) for i in part]
                sample_ids = [flat[i][0] for i in part]
                if max(s for s, _ in spans) >= min(e for _, e in spans):
                    continue  # no span common to ALL members
                if len(set(sample_ids)) != len(sample_ids):
                    continue  # a sample appears twice -- ambiguous, leave it alone
                common_start = max(s for s, _ in spans)
                common_end = min(e for _, e in spans)
                verifiable_text: str | None = None
                for i in part:
                    proposal = flat[i][1]
                    if len(proposal.stated_span) != proposal.span_end - proposal.span_start:
                        continue
                    offset = common_start - proposal.span_start
                    verifiable_text = proposal.stated_span[offset:offset + (common_end - common_start)]
                    break
                if verifiable_text is not None and not re.search(r"\w", verifiable_text, re.UNICODE):
                    continue  # punctuation/whitespace overlap is not a grounded claim anchor
                groups.append([(flat[i][0], flat[i][1]) for i in sorted(part)])
                grouped.update(part)
    for i, (si, p) in enumerate(flat):
        if i not in grouped:
            groups.append([(si, p)])
    return groups


def _canonical_aligned_proposal(
    proposal: TypedScalarProposal,
    candidates: list[TypedScalarProposal],
) -> TypedScalarProposal:
    """Return the winner grounded to the deterministic intersection shared by its quote variants.

    The intersection is independent of sample order and is still an exact source substring, so one
    k-sample decision cannot pick a different durable ``source_key`` merely because sample order
    changed. Directly-constructed test proposals may carry synthetic offsets that do not match their
    quote length; those use the shortest candidate's location while preserving the already-selected
    winning interpretation.
    """
    if len(candidates) < 2:
        return proposal
    start = max(candidate.span_start for candidate in candidates)
    end = min(candidate.span_end for candidate in candidates)
    fallback = min(
        candidates,
        key=lambda candidate: (
            candidate.span_end - candidate.span_start,
            candidate.span_start,
            candidate.span_end,
            candidate.source_key,
        ),
    )
    if start >= end:
        return replace(
            proposal,
            stated_span=fallback.stated_span,
            span_start=fallback.span_start,
            span_end=fallback.span_end,
        )
    for candidate in sorted(candidates, key=lambda item: item.source_key):
        if len(candidate.stated_span) != candidate.span_end - candidate.span_start:
            continue
        offset = start - candidate.span_start
        quote = candidate.stated_span[offset:offset + (end - start)]
        if quote and re.search(r"\w", quote, re.UNICODE):
            return replace(proposal, stated_span=quote, span_start=start, span_end=end)
    return replace(
        proposal,
        stated_span=fallback.stated_span,
        span_start=fallback.span_start,
        span_end=fallback.span_end,
    )


def _readable_vote(label: str) -> str:
    """Render one vote key for the audit trail. Pure; used only for observability.

    `_interpretation_label` joins its 8 fields with \\x1f, and non-votes are the \\x00-prefixed
    sentinels. Both are control characters that survive JSON but are unreadable in a details blob,
    so votes become `subject|attribute|scope|kind|unit|op|value|when` and sentinels become plain
    words. Unknown shapes are returned unchanged rather than mangled.
    """
    if label == _VOTE_ABSENT:
        return "(absent)"
    if label == _VOTE_CONFLICTED:
        return "(conflicted)"
    return label.replace("\x1f", "|")
