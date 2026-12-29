"""Pure enrichment helpers shared by pipeline steps.

Part of menhir.services.enrichment_steps; re-exported by that facade.
"""

from __future__ import annotations

from datetime import (
    datetime,
    timezone,
)
from typing import Any

from menhir.domain.secret_scrub import (
    non_refusing_policy,
    prepare_memory_text,
)
from menhir.domain.self_identity import normalize_logical_namespace
from menhir.domain.temporal import parse_iso8601
from menhir.infrastructure.graphiti_candidate_capture import mark_capture_incomplete
from menhir.infrastructure.publish_fence import (
    LINK_OUTCOME_COLLAPSED,
    LINK_OUTCOME_EMPTY,
    LINK_OUTCOME_EXTRACTED,
    LINK_OUTCOME_POLICY_EMPTY,
)
from menhir.infrastructure.graphiti_extraction_policy import policy_empty_reason
from menhir.services.ingest_limits import (
    CHARS_PER_ESTIMATED_TOKEN,
    MAX_DIFF_CHARS,
)
from menhir.services.enrichment_steps_context import (
    logger,
    EnrichmentContext,
)


# ---------------------------------------------------------------------------
# Pure helpers (no ctx needed)
# ---------------------------------------------------------------------------

def failure_details_from_exception(exc: Exception) -> dict[str, object]:
    """Extract optional structured diagnostics carried on enrichment exceptions."""

    details = getattr(exc, "menhir_failure_details", None)
    if isinstance(details, dict):
        return dict(details)
    return {}


def record_retention_sources(
    graph_adapter: Any,
    node_uuids: list[str],
    *,
    source_episode_uuid: str,
    namespace: str,
    executor: Any = None,
) -> None:
    """Record source provenance without copying the source's mutable flag state."""

    graph_adapter.record_retention_sources(
        source_episode_uuid=source_episode_uuid,
        entity_uuids=node_uuids,
        namespace=namespace,
        **_executor_kw(executor),
    )


def _executor_kw(executor: Any) -> dict[str, Any]:
    """``executor=`` only when fenced, so adapters predating CF-337 keep their signature."""
    return {} if executor is None else {"executor": executor}


def compose_episode_body(claimed: dict[str, object], max_estimated_tokens: int | None = None) -> str:
    """Build the episode body sent to Graphiti, appending any attached diff.

    With ``max_estimated_tokens`` the diff is truncated (or dropped) so the composed body fits the
    preflight budget, so an episode intake accepted is never parked only because of its diff.
    Production callers must pass the budget; test_every_production_compose_call_passes_the_preflight_budget
    enforces it.
    """

    content = prepare_memory_text(str(claimed.get("content") or ""), policy=non_refusing_policy())
    diff = claimed.get("diff")
    if not diff:
        return content
    raw_diff = str(diff).strip()
    if not raw_diff:
        return content
    # Redact BEFORE truncating: slicing raw text can cut a secret in half so no pattern matches the
    # remainder, and a redaction marker can be longer than the value it replaced, so the budget is
    # judged on the redacted body.
    diff_text = prepare_memory_text(raw_diff, policy=non_refusing_policy())
    header = f"{content}\n\n--- git diff ---\n"
    marker = "\n... [diff truncated]"
    keep = MAX_DIFF_CHARS
    budget_chars = None
    if max_estimated_tokens is not None and max_estimated_tokens > 0:
        budget_chars = CHARS_PER_ESTIMATED_TOKEN * max_estimated_tokens
        keep = min(keep, budget_chars - len(header) - len(marker))
    while keep > 0:
        candidate = diff_text[:keep] + marker if len(diff_text) > keep else diff_text
        body = prepare_memory_text(f"{header}{candidate}", policy=non_refusing_policy())
        if budget_chars is None or len(body) <= budget_chars:
            return body
        # The final pass can only grow the text by redacting a cut fragment; shrink by the overshoot.
        keep -= len(body) - budget_chars
    return content


def claimed_namespace(ctx: EnrichmentContext) -> str:
    """The logical namespace of the claimed episode: the one normalizer every pipeline step uses."""
    return normalize_logical_namespace(ctx.claimed.get("namespace"))


def _compose_ctx_episode_body(ctx: EnrichmentContext) -> str:
    return compose_episode_body(ctx.claimed, ctx.graphiti_episode_max_estimated_tokens)


def coerce_reference_time(value: object | None) -> datetime:
    """Convert stored graph timestamps to a timezone-aware Python datetime.

    `None` is the EXPECTED default: a live turn has no `occurred_at` and "now" is the correct world
    time for it. A NON-None value that is not a datetime is different -- a caller supplied a time and
    it is being discarded, so the episode will be stamped with ingestion time instead of when it
    actually happened. That must be loud.

    Silence here cost a corpus. On 2026-07-02 archolith-bench recorded that menhir "does NOT backdate
    a fresh benchmark ingest" and shipped a backfill script rather than a fix; the scalar-ku corpus
    built on 2026-07-22 landed with 1707 of 2862 episodes (62%) carrying ingestion time as `valid_at`.
    Supersession orders by `valid_at`, so "which value is current" was decided by ingest order for
    most of that corpus -- and nothing anywhere logged above DEBUG while it happened.
    """

    if hasattr(value, "to_native"):
        value = value.to_native()
    if isinstance(value, str):
        # ISO-8601 text: what a claim stores from the API, and what Falkor reads back for an
        # instant (``Z``, offsets, or a ``[UTC]`` suffix). Unparseable text stays loud below.
        parsed = parse_iso8601(value)
        if parsed is not None:
            value = parsed
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value
    if value is not None:
        logger.warning(
            "reference_time %r (%s) is not a datetime; stamping this episode with ingestion time. "
            "Backdated history will supersede in the WRONG order.",
            value, type(value).__name__,
        )
    # #469: under capture the wall clock is a hidden input. A claim with no recorded time
    # (neither reference_time nor queued_at) is unavailable, so the capture cannot be complete.
    mark_capture_incomplete("no_reference_time" if value is None else "reference_time_not_datetime")
    return datetime.now(timezone.utc)


def estimate_episode_tokens(episode_body: str) -> int:
    """Estimate prompt tokens conservatively from raw text length."""

    rendered = str(episode_body or "")
    if not rendered:
        return 0
    return max(1, (len(rendered) + CHARS_PER_ESTIMATED_TOKEN - 1) // CHARS_PER_ESTIMATED_TOKEN)


def build_episode_preflight_rejection(
    episode_body: str,
    max_estimated_tokens: int,
) -> dict[str, int | str] | None:
    """Return a synthetic terminal error when the raw episode is obviously too large.

    Takes explicit params (not ctx) because the legacy ``ingest_episode()``
    path also calls this function.
    """

    limit = max(0, int(max_estimated_tokens))
    if limit == 0:
        return None

    rendered = str(episode_body or "")
    char_count = len(rendered)
    estimated_tokens = estimate_episode_tokens(rendered)
    if estimated_tokens <= limit:
        return None

    return {
        "code": "episode_preflight_too_large",
        "error": (
            "episode_preflight_too_large "
            f"estimated_tokens={estimated_tokens} limit={limit} chars={char_count}"
        ),
        "estimated_tokens": estimated_tokens,
        "limit": limit,
        "char_count": char_count,
    }


def _compensate_if_erased(ctx: EnrichmentContext, resolved_episode_uuid: str) -> None:
    """Erase the Graphiti twin when the queue node was erased mid-enrichment."""
    try:
        erased = getattr(ctx.graph_adapter, "episode_erased_by_user", None)
        if erased is None or not erased(ctx.episode_uuid):
            return
        from menhir.services.erasure_compensation import compensate_erased_enrichment

        compensate_erased_enrichment(
            ctx.graph_adapter, ctx.episode_uuid, str(resolved_episode_uuid)
        )
    except Exception as failure:  # noqa: BLE001 - best effort, log type only
        logger.warning(
            "Erasure compensation check failed episode_id=%s error=%s", ctx.episode_uuid, type(failure).__name__
        )


def _receipt_self_bound(receipt: Any) -> bool:
    """Whether this extraction's receipt bound a self tier (explicit or inferred)."""
    return bool(
        receipt is not None
        and (
            getattr(getattr(receipt, "self_bind_result", None), "bound", False)
            or getattr(getattr(receipt, "inferred_bind_result", None), "bound", False)
        )
    )


def _receipt_raw_nonempty(receipt: Any, episode_key: str) -> bool:
    """Whether the receipt is for this episode and the LLM returned raw entities or edges."""
    return bool(
        receipt is not None
        and receipt.episode_key == episode_key
        and (receipt.raw_entity_count > 0 or receipt.raw_edge_count > 0)
    )


def link_extraction_outcome(
    receipt: Any, episode_key: str, *, persisted: bool
) -> dict[str, Any]:
    """The outcome a publish records with its twin link (#905), decided like ``stamp_and_finalize``.

    ``persisted``: the publish wrote entity nodes or edges. Otherwise a receipt for this episode
    with raw content is policy-empty or a collapse; anything else is a plain empty extraction.
    ``self_bound`` records that this extraction bound a self tier, for finalize-from-link.
    """
    self_bound = _receipt_self_bound(receipt)
    reason = None
    if persisted:
        outcome = LINK_OUTCOME_EXTRACTED
    elif _receipt_raw_nonempty(receipt, episode_key):
        reason = policy_empty_reason(receipt)
        outcome = LINK_OUTCOME_POLICY_EMPTY if reason is not None else LINK_OUTCOME_COLLAPSED
    else:
        outcome = LINK_OUTCOME_EMPTY
    return {"outcome": outcome, "policy_empty_reason": reason, "self_bound": self_bound}
