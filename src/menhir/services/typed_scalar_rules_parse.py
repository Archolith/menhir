"""One extraction pass and per-row validation into grounded proposals.

Part of menhir.services.typed_scalar_rules; re-exported by that facade.
"""

from __future__ import annotations

import math
import re
from typing import (
    Any,
    Callable,
)

from menhir.domain.assertion_operations import (
    APPROXIMATE_OPERATION,
    MODEL_OPERATIONS,
    adjusts_value,
    approximates_value,
    ends_value,
    is_counting_occurrence,
    sets_value,
)
from menhir.domain.typed_assertion import (
    COUNTABLE_KINDS,
    IMPORTANCE_LEVELS,
    VALUE_KINDS,
    validate_value,
)
from menhir.services.seam_types import LlmComplete
from menhir.services.typed_scalar_rules_gate import _clean_count_text
from menhir.services.typed_scalar_rules_grounding import (
    _req_str,
    _opt_str,
    _normalize_when,
    _ground_span,
    _VALUE_IN_SPAN_KINDS,
    _span_states_value,
    _denied_by_have,
    _scalar_source_mismatch,
    _attributed_drop,
)
from menhir.services.typed_scalar_rules_prompt import (
    TYPED_SCALAR_SYSTEM_PROMPT,
    TYPED_SCALAR_SYSTEM_PROMPT_APPROXIMATE,
)
from menhir.services.typed_scalar_rules_proposal import (
    TypedScalarProposal,
    _parse_json_array,
    _expand_episode_envelopes,
    _coerce_value,
    _money_value,
    _duration_value,
    _money_currency_from_source,
    _measurement_unit_from_source,
    _clock_time_from_source,
    _count_value_from_source,
    _numberless_count_stop,
    _boolean_source_polarity,
    _req_episode_index,
)
from menhir.services.typed_scalar_rules_semantics import (
    _ACTIVITY_MODAL_RE,
    _OCCURRENCE_NEGATED_RE,
    _activity_source_context,
    _occurrence_vetoed_v2,
    _activity_clause_context,
    _activity_scalar_admission_reason,
    is_ambiguous_exact,
    _approximate_relabel,
)
from menhir.services.typed_scalar_rules_source import (
    _DURATION_UNIT_SECONDS,
    _SNAKE_RE,
    _ended_state,
    _canon_modifier,
    _canon_attribute,
    _normalize_interval_frequency,
)
from menhir.services.typed_scalar_rules_temporal import (
    _FUTURE_REL_RE,
    resolve_temporal_disposition,
)


def extract_typed_scalars_once(
    episodes: list[Any], llm_complete: LlmComplete,
    *, on_drop: "Callable[[str], None] | None" = None,
    system_prompt: "str | None" = TYPED_SCALAR_SYSTEM_PROMPT,
    allowed_operations: "frozenset[str] | None" = MODEL_OPERATIONS,
    claim_ordinal: int = 0,
    context: str = "",
    counting_v2: bool = False,
    on_unclean: "Callable[[int | None], None] | None" = None,
    approximate: bool = False,
) -> list[TypedScalarProposal]:
    """One typed-scalar extraction pass: prose -> validated, grounded `TypedScalarProposal`s.

    `on_unclean` (optional, counting re-version) is called with each episode index this pass did not
    fully read (a dropped row, a missing or bad envelope), or None when the whole pass is unreadable.

    `approximate` (#519, default off) keeps a hedged single number as an `approximate` row instead of
    dropping it, and swaps the scalar-lane default prompt for the one that asks for the stated number.
    The model never names `approximate`: it is not in `allowed_operations`.

    `episodes` are objects with `.uuid` and `.content` (e.g. `perception.Episode`). A row survives
    ONLY if every required field is an actual non-blank string (`subject`, `attribute`, `operation`,
    `stated_span`), `operation` is explicitly present, `episode` is a real in-range integer,
    `attribute` is canonical snake_case, the value passes the domain `validate_value`, any supplied
    `when` parses as ISO, and `stated_span` occurs EXACTLY ONCE in the episode text (unique grounding
    -> located offsets; zero/multiple -> dropped as ungrounded/ambiguous). Everything else fails
    closed to omission â€” malformed model output never acquires a semantic default. `claim_ordinal`
    is always 0: identity comes from the located span, not model output order, so re-ordering rows
    (across k samples or a retry) cannot change a claim's durable `source_key`. Pure given the
    injected `llm_complete`; writes nothing.

    `on_drop` is an OPTIONAL observability seam: when supplied it is called once per DISCARDED row
    with a short reason, and ONCE for a whole-response parse failure (`malformed_json` /
    `not_a_json_array`, both of which yield zero rows). A discarded row is indistinguishable
    downstream from a claim the model never emitted, which is what made the measured 72% "absence"
    band uninterpretable -- this makes the two separable. The response-level case matters more than
    the row-level one: a truncated pass is not an abstention but a lost sample, and at threshold=1.0
    a lost sample vetoes every claim in the batch. It is injected rather than emitted from here so
    the function stays pure by default (25 call sites, almost all tests, are unaffected) and so the
    audit emit lives with the other emits in the caller."""
    if not episodes:
        return []
    # None means "scalar lane defaults" (callers forward optional lane selectors unchanged).
    if system_prompt is None or (approximate and system_prompt is TYPED_SCALAR_SYSTEM_PROMPT):
        system_prompt = (
            TYPED_SCALAR_SYSTEM_PROMPT_APPROXIMATE if approximate else TYPED_SCALAR_SYSTEM_PROMPT)
    if allowed_operations is None:
        allowed_operations = MODEL_OPERATIONS

    def _drop(reason: str) -> None:
        if on_drop is not None:
            on_drop(reason)
    log = "\n".join(f"[{i}] {getattr(e, 'content', '')}" for i, e in enumerate(episodes))
    user_message = f"{context}\n\n{log}" if context else log
    raw_rows, parse_failure = _parse_json_array(llm_complete(system_prompt, user_message))
    if parse_failure is not None:
        _drop(parse_failure)
        if on_unclean is not None:
            on_unclean(None)
    else:
        raw_rows = _expand_episode_envelopes(raw_rows, len(episodes), _drop, on_unclean)

    out: list[TypedScalarProposal] = []
    for row in raw_rows:
        row_drop = _drop if on_unclean is None else _attributed_drop(
            _drop, on_unclean,
            _req_episode_index(row, len(episodes)) if isinstance(row, dict) else None)
        proposal = parse_scalar_row(
            row, episodes, row_drop,
            allowed_operations=allowed_operations, claim_ordinal=claim_ordinal,
            counting_v2=counting_v2, approximate=approximate)
        if proposal is not None:
            out.append(proposal)
    return out

def parse_scalar_row(
    row: Any, episodes: list[Any], drop: "Callable[[str], None]",
    *, allowed_operations: frozenset[str] = MODEL_OPERATIONS, claim_ordinal: int = 0,
    counting_v2: bool = False, approximate: bool = False,
) -> "TypedScalarProposal | None":
    """Validate ONE raw model row into a grounded proposal, or None with a `drop` reason.

    Lifted verbatim out of `extract_typed_scalars_once` so experimental extraction protocols (see
    .agent/archive/plans/menhir-proposer-reviewer-vocabulary-experiment-plan.md) admit rows through the
    IDENTICAL rules -- required fields, canonical attribute, kind-typed value, unique span grounding,
    hedged-value abstention, temporal disposition. A second implementation of these rules would drift
    from this one and silently make experiment arms incomparable to the baseline they are scored
    against.

    Pure. `drop` is called at most once, immediately before returning None.
    """
    if not isinstance(row, dict):
        drop("not_an_object")
        return None
    # required non-blank strings â€” no defaults, no coercion from non-string types.
    subject_text = _req_str(row, "subject")
    attribute = _req_str(row, "attribute")
    operation = _req_str(row, "operation")
    stated_span = _req_str(row, "stated_span")
    if subject_text is None or attribute is None or operation is None or stated_span is None:
        drop("missing_required_field")
        return None
    attribute = attribute.lower()
    operation = operation.lower()
    if not _SNAKE_RE.match(attribute) or operation not in allowed_operations:
        drop("bad_attribute_or_operation")
        return None
    attribute = _canon_attribute(attribute, stated_span)
    value_kind = _req_str(row, "value_kind")
    if value_kind is None or value_kind.lower() not in VALUE_KINDS:
        drop("bad_value_kind")
        return None
    value_kind = value_kind.lower()

    # optional textual fields: '' when absent, dropped when present-but-non-string.
    scope = _opt_str(row, "scope")
    unit = _opt_str(row, "unit")
    display = _opt_str(row, "display")
    if scope is None or unit is None or display is None:
        drop("bad_optional_field")
        return None

    idx = _req_episode_index(row, len(episodes))
    if idx is None:
        drop("bad_episode_index")
        return None
    episode_uuid = str(getattr(episodes[idx], "uuid", "") or "").strip()
    if not episode_uuid:
        drop("unresolvable_episode")
        return None  # unresolvable provenance -> cannot ground

    count_value_unresolved = False
    numberless_stop = False
    importance = ""
    count_object = count_item = count_action = ""
    normalized_frequency = (
        _normalize_interval_frequency(stated_span)
        if value_kind == "frequency" and not adjusts_value(operation)
        else None
    )
    if is_counting_occurrence(operation):
        if value_kind not in COUNTABLE_KINDS:
            drop("occurrence_kind_not_countable")
            return None
        raw_importance = row.get("importance")
        importance = raw_importance.strip().lower() if isinstance(raw_importance, str) else ""
        if importance not in IMPORTANCE_LEVELS:
            drop("bad_importance")
            return None
        count_object, count_item, count_action = (
            _clean_count_text(row.get(k)) for k in ("object", "item", "action"))
        raw_value = row.get("value")
        if value_kind == "count":
            unit = ""
            if raw_value is None:
                value = 1
            else:
                value = _occurrence_count_value(raw_value)
                if value is None:
                    drop("value_failed_validation")
                    return None
                if value != 1 and not _span_states_value(value, stated_span):
                    drop("value_not_in_span")
                    return None
        else:
            unit = _money_currency_from_source(stated_span)
            if unit is None:
                drop("money_currency_unresolved")
                return None
            value = _money_value(raw_value, "delta")
    elif normalized_frequency is not None:
        value, unit = normalized_frequency
    elif value_kind == "duration":
        normalized_duration = _duration_value(row.get("value"), unit, operation)
        if normalized_duration is None:
            # A known unit with an unparseable value is a validation failure, not an unknown unit.
            if unit.strip().lower() in _DURATION_UNIT_SECONDS:
                drop("value_failed_validation")
            else:
                drop("duration_unit_unresolved")
            return None
        value, unit = normalized_duration
    elif value_kind == "money":
        unit = _money_currency_from_source(stated_span)
        if unit is None:
            drop("money_currency_unresolved")
            return None
        value = _money_value(row.get("value"), operation)
    elif value_kind == "measurement":
        unit = _measurement_unit_from_source(stated_span)
        if unit is None:
            drop("measurement_unit_unresolved")
            return None
        value = _coerce_value(value_kind, operation, row.get("value"))
    elif value_kind == "clock_time":
        value = _clock_time_from_source(stated_span, row.get("value"))
        unit = ""
        if value is None:
            drop("clock_time_unresolved")
            return None
    elif (value_kind == "count" and (sets_value(operation) or ends_value(operation))
          and any(sets_value(o) for o in allowed_operations)
          and _numberless_count_stop(stated_span)):
        # "I don't have cats anymore" states no number, so the count is now 0. Whatever number the
        # model supplied is ignored: it is not in the source (#170 item 5).
        operation, value, unit, numberless_stop = "absolute", 0, "", True
    elif value_kind == "count":
        model_value = _coerce_value(value_kind, operation, row.get("value"))
        try:
            validate_value(value_kind, operation, model_value)
        except (ValueError, OverflowError):
            # Source authority may correct a plausible numeric estimate, but it must not launder a
            # malformed or fractional model field into a valid count.
            drop("value_failed_validation")
            return None
        value = _count_value_from_source(stated_span, operation, model_value)
        unit = ""
        if value is None:
            # Preserve the parser's provenance precedence: an ambiguous/unlocatable span is first
            # an ungrounded claim, even when its text also lacks a usable source count.
            count_value_unresolved = True
            value = model_value
    else:
        value = _coerce_value(value_kind, operation, row.get("value"))
        if value_kind in {"boolean", "status", "weekday"}:
            unit = ""
        if value_kind in {"status", "weekday"} and isinstance(value, str):
            value = value.lower()
    try:
        validate_value(value_kind, operation, value)
    except (ValueError, OverflowError):
        drop("value_failed_validation")
        # not well-typed for its kind -> drop. OverflowError is defense-in-depth: the domain
        # validator already fails an oversized int closed with ValueError, but catching it here
        # too guarantees one malformed proposal can never abort the whole extraction pass.
        return None
    if value_kind == "boolean":
        source_polarity = _boolean_source_polarity(stated_span)
        source = str(getattr(episodes[idx], "content", "") or "")
        if source_polarity is True and _denied_by_have(attribute, source, stated_span):
            source_polarity = None  # the per-word source check below decides
        if source_polarity is not None and source_polarity is not value:
            drop("boolean_source_mismatch")
            return None

    when_ok, when = _normalize_when(row)
    if not when_ok:
        drop("malformed_when")
        return None  # a supplied-but-malformed date must not reach valid_at

    content = str(getattr(episodes[idx], "content", "") or "")
    span = _ground_span(content, stated_span)
    if span is None:
        drop("span_not_uniquely_located")
        return None  # not uniquely located in the source -> ungrounded/ambiguous -> does not exist
    span_start, span_end = span
    if count_value_unresolved:
        drop("count_value_unresolved")
        return None

    # Activity-count rows need one additional source-shape guard.  The model may correctly fill the
    # typed schema for a hypothetical total or a single event, but those are not durable cumulative
    # scalars.  Use only the punctuation-delimited clause prefix ending at the grounded span so a
    # modal in trailing text cannot veto an otherwise valid observation.
    activity_rejection = None if is_counting_occurrence(operation) else _activity_scalar_admission_reason(
        attribute=attribute,
        value_kind=value_kind,
        operation=operation,
        source_context=_activity_source_context(content, span_start, span_end),
        event_context=_activity_clause_context(content, span_start, span_end),
    )
    if activity_rejection is not None:
        drop(activity_rejection)
        return None
    # An occurrence must be a happening that took place. Planned, hypothetical or negated wording in
    # the grounded clause ("I'm going to visit", "if I visit", "I didn't visit") is not one, whatever
    # the model emitted. Fails closed: a dropped row can only undercount.
    if is_counting_occurrence(operation):
        occurrence_context = _activity_source_context(content, span_start, span_end)
        if counting_v2:
            not_happened = _occurrence_vetoed_v2(content, span_start, span_end)
        else:
            not_happened = bool(
                _ACTIVITY_MODAL_RE.search(occurrence_context)
                or _FUTURE_REL_RE.search(occurrence_context)
                or _OCCURRENCE_NEGATED_RE.search(occurrence_context))
        if not_happened:
            drop("occurrence_not_happened")
            return None

    # Hedged-value abstention: an underdetermined statement ("about 30 or 40", "around 7, sometimes
    # 7:30") must not become an exact scalar. Drop it here (span-local + deterministic) so the gate
    # sees no vote for it and the claim abstains, rather than admitting an over-confident value the k
    # samples happened to agree on. A genuine [lo, hi] range value is exempt.
    # #519, flag on: a single number hedged ONLY by an approximation cue ("about 400,000") is kept
    # as an `approximate` claim instead of dropped. A pure function of span, value and kind, so all k
    # samples agree. Every other hedge still drops here, and so do the checks below.
    if approximate and not numberless_stop and _approximate_relabel(
            stated_span, value, operation, value_kind):
        operation = APPROXIMATE_OPERATION
    elif is_ambiguous_exact(stated_span, value, operation):
        drop("hedged_value")
        return None

    # Ended-state framing ("I no longer have 3 cars", "I used to weigh 90 kg") states a value that is
    # NOT current. The contract for that is operation=expire (kept), never an absolute/delta current
    # value; booleans are handled by source polarity above (ended -> false).
    if (value_kind != "boolean"
            and (sets_value(operation) or adjusts_value(operation) or approximates_value(operation))
            and not numberless_stop
            and _ended_state(stated_span)):
        drop("ended_state")
        return None

    # When-discipline: deterministically resolve temporal grounding from the span. A past-only,
    # unresolvable, bounded, or model-conflicting claim is DROPPED (never votes / persists). When an
    # explicit source date resolves, `when` becomes that SOURCE-derived timestamp (never the model's);
    # otherwise `when` is None and bind falls to the episode reference -- so a hallucinated model date
    # can never reach valid_at, on any operation (incl expire). All k samples decide identically.
    _ep_ref = getattr(episodes[idx], "reference_time", None)
    _disp, _keep, when = resolve_temporal_disposition(stated_span, when, operation, _ep_ref)
    if not _keep:
        drop(f"temporal_{_disp}")
        return None

    # Semantic grounding (#89), last so every earlier drop keeps its reason: a model-supplied money or
    # measurement value must be stated in its own quote, or the evidence cannot justify it.
    if value_kind in _VALUE_IN_SPAN_KINDS and not _span_states_value(value, stated_span):
        drop("value_not_in_span")
        return None
    source_mismatch = _scalar_source_mismatch(
        value_kind=value_kind, operation=operation, value=value, unit=unit, attribute=attribute,
        subject_text=subject_text, content=content, span_start=span_start, span_end=span_end,
        value_from_source=normalized_frequency is not None,
    )
    if source_mismatch is not None:
        drop(source_mismatch)
        return None

    return TypedScalarProposal(
        subject_text=subject_text,
        attribute=attribute,
        scope=_canon_modifier(scope),
        value_kind=value_kind,
        unit=_canon_modifier(unit),
        operation=operation,
        value=value,
        stated_span=stated_span,
        episode_uuid=episode_uuid,
        span_start=span_start,
        span_end=span_end,
        when=when,
        display=display,
        claim_ordinal=claim_ordinal,
        importance=importance,
        count_object=count_object, count_item=count_item, count_action=count_action,
    )

def _occurrence_count_value(raw: Any) -> "int | None":
    """A model-stated occurrence count as an int >= 1, or None when it is not one."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        number = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw) or raw != int(raw):
            return None
        number = int(raw)
    elif isinstance(raw, str) and re.fullmatch(r"\d+", raw.strip()):
        number = int(raw.strip())
    else:
        return None
    return number if number >= 1 else None
