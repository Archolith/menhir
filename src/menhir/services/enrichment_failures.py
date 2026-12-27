"""Shared enrichment failure classification helpers."""

from __future__ import annotations

from menhir.domain.self_identity import SelfSubjectEndpointCollisionError
from menhir.infrastructure.episode_lifecycle_core import CONTEXT_WINDOW_MARKERS
from menhir.infrastructure.episode_repository import is_context_window_error_text
from menhir.infrastructure.fence_reasons import (
    PERMANENT_FENCE_REASONS,
    TRANSIENT_FENCE_REASONS,
)
from menhir.infrastructure.openai_rate_limit import (
    BILLING_TEXT_MARKERS,
    QUOTA_REASON_CODE,
    TRANSIENT_PAYMENT_REASON_CODE,
    billing_marker_in_text,
    find_quota_exhaustion,
    find_transient_payment_refusal,
)

_MANUAL_REVIEW_TYPE_NAMES = {
    "jsondecodeerror",
    "validationerror",
    # graphiti_extraction_policy.CombinedExtractionShapeError: JSON that is not an object (#483).
    "combinedextractionshapeerror",
}
_MANUAL_REVIEW_MARKERS = (
    "jsondecodeerror",
    "validationerror",
    "expecting value",
    "malformed json response",
    "empty json response",
    "extra data",
    "unterminated string",
    "invalid control character",
    "invalid \\escape",
    "invalid json",
    "validation error",
    "field required",
    "input should be",
)
_TERMINAL_ERROR_MARKERS = (
    "zero_extraction",
    "episode_preflight_too_large",
)
_RETRYABLE_ERROR_MARKERS = (
    "combined_extraction_collapsed",
    "failed to load model",
    "model unloaded",
    "model is unloaded",
    "operation canceled",
    "graphiti unavailable",
    "neo.clienterror.statement.entitynotfound",
    "timeout",
    "timed out",
    "connection",
    "refused",
    "503",
    "429",
    # CF-307: Graphiti rewraps a provider 429 as its own RateLimitError, whose text has no "429".
    # Quota is converted to provider_quota_exhausted before this is reached (see the quota check).
    "rate limit exceeded",
    # OpenRouter's transient 402 (concurrent-request budget), as persisted text.
    "in_flight_budget_exhausted",
)
_RETRYABLE_TYPE_NAMES = {"ratelimiterror"}
#: A budget refusal is a POLICY decision, not a provider fault. It reaches this classifier only
#: on a surface where the budget actually binds (graphiti's instrumented client today; every
#: surface once CF-234's enforcing half lands).
#:
#: It must never be graded `retryable`. A per-job overrun is deterministic -- the same episode
#: re-extracts roughly the same entities and re-runs the same judge fan-out -- so retrying it
#: spends the budget again to reach the same refusal. That is the one classification that turns
#: a cost control into a cost amplifier.
#:
#: `manual_review` rather than `terminal` because an operator CAN make this episode succeed, by
#: raising the cap: it is a policy limit, not a structural impossibility. Both park the episode
#: permanently (`_NEVER_RETRIED_CLASSIFICATIONS`), so this changes no behaviour today -- the
#: refusal already landed in `manual_review` by falling through every marker list. What changes
#: is that it now lands there by DECISION, and is greppable as its own cause.
_BUDGET_REFUSAL_MARKERS = (
    "exceeded its per-job llm budget",
    "exhausted its llm call budget",
)
_BUDGET_REFUSAL_TYPE_NAMES = {"llmbudgetexceeded"}

#: The SESSION-WINDOW half of the budget, split out because it has the OPPOSITE retry semantics
#: to the per-job half above, and collapsing the two is what parked 26 real memories.
#:
#: A per-job overrun is deterministic: the same episode re-extracts the same entities and re-runs
#: the same judge fan-out, so a retry reaches the identical refusal. A session-window refusal is
#: "too many calls in the last N seconds" -- it is TIME-BOUND and clears on its own. Confirmed by
#: execution 2026-08-23: episode 02d9d306 failed on the session window and later succeeded
#: unchanged, with no code or config difference other than a fresh window.
#:
#: Matched on MESSAGE only, deliberately. Both refusals raise `LlmBudgetExceeded`, so the type is
#: useless for telling them apart, and the whole point here is which of the two it is. A refusal
#: this cannot positively identify as session-scoped stays `manual_review` -- the fail-CLOSED
#: direction, since wrongly retrying a deterministic overrun turns a cost control into a cost
#: amplifier, while wrongly parking a transient one only costs an operator a requeue.
_SESSION_WINDOW_REFUSAL_MARKERS = (
    "exhausted its llm call budget",
)

_UNKNOWN_REMOTE_TIMEOUT_MARKERS = (
    "graphiti add_episode timed out",
    "remote completion status unknown",
)


DEADLINE_REASON_CODE = "enrichment_deadline_exceeded"


class EnrichmentDeadlineExceeded(RuntimeError):
    """The worker abandoned an episode that ran past the hard enrichment ceiling."""


def _normalize_error_text(error: object | None) -> str:
    return str(error or "").strip().lower()


def _normalize_error_type(error: object | None, error_type: object | None) -> str:
    if error_type is not None:
        return str(error_type).strip().lower()
    if error is None:
        return ""
    return type(error).__name__.strip().lower()


def is_graphiti_output_parse_error(error: object | None, *, error_type: object | None = None) -> bool:
    """Return True when Graphiti/model output failed JSON or schema parsing."""

    normalized_type = _normalize_error_type(error, error_type)
    if normalized_type in _MANUAL_REVIEW_TYPE_NAMES:
        return True

    error_text = _normalize_error_text(error)
    return any(marker in error_text for marker in _MANUAL_REVIEW_MARKERS)


def is_budget_refusal(error: object | None, *, error_type: object | None = None) -> bool:
    """Whether this failure is an LLM budget refusal rather than a provider fault.

    Matched on the exception TYPE first and the message only as a fallback: the type is exact,
    and the message is the part a future edit is most likely to reword.
    """
    if _normalize_error_type(error, error_type) in _BUDGET_REFUSAL_TYPE_NAMES:
        return True
    text = _normalize_error_text(error)
    return any(marker in text for marker in _BUDGET_REFUSAL_MARKERS)


def is_session_window_refusal(error: object | None, *, error_type: object | None = None) -> bool:
    """Whether this is the TIME-BOUND session-window refusal rather than a per-job overrun.

    Fails closed: anything not positively identified as session-scoped is not one. See
    `_SESSION_WINDOW_REFUSAL_MARKERS` for why the exception type cannot be used here.
    """
    if not is_budget_refusal(error, error_type=error_type):
        return False
    text = _normalize_error_text(error)
    return any(marker in text for marker in _SESSION_WINDOW_REFUSAL_MARKERS)


_FENCE_TYPE_NAMES = frozenset({"publishfenced", "fencelost", "copyfenced"})
_FENCE_PREFIXES = ("publish_fenced:", "fence_lost:", "copy_fenced:")
_FENCE_TYPE_TO_PREFIX = {
    "publishfenced": "publish_fenced",
    "fencelost": "fence_lost",
    "copyfenced": "copy_fenced",
}


def _fence_type_name(error: object | None) -> str | None:
    """The fence type name for ``error``, including PublishFenced/FenceLost/CopyFenced subclasses.

    Matched on type name only, like the existing classification checks; no publish_fence import
    is used here to avoid import cycles.
    """
    if error is None or not isinstance(error, BaseException):
        return None
    name = type(error).__name__.lower()
    if name in _FENCE_TYPE_NAMES:
        return name
    for base in type(error).__mro__[1:]:
        if base.__name__.lower() in _FENCE_TYPE_NAMES:
            return base.__name__.lower()
    return None


def _fence_reason_from_text(text: str) -> str | None:
    """Extract the reason from persisted fence text such as ``publish_fenced: uuid_not_reserved``."""
    for prefix in _FENCE_PREFIXES:
        if text.startswith(prefix):
            reason = text[len(prefix) :].strip().lstrip(":").strip()
            return reason or None
    return None


def persisted_failure_text(error: BaseException) -> str:
    """The processing_error text for ``error``, classified the same way the exception is.

    Fence exceptions are persisted as ``publish_fenced: <reason>``,
    ``fence_lost: <reason>`` or ``copy_fenced: <reason>`` so the retry poller, which re-grades
    only this text, reaches the same verdict as the exception classifier. A transient 402 whose
    only sign is a Retry-After hint leaves nothing in ``str(error)`` to match, so it gets the
    reason code as a prefix.
    """
    fence_type = _fence_type_name(error)
    text = str(error)
    if fence_type is not None:
        prefix = _FENCE_TYPE_TO_PREFIX[fence_type]
        reason = str(getattr(error, "reason", None) or text)
        if not text.lower().startswith(prefix + ":"):
            return f"{prefix}: {reason}"
        return text
    if (
        find_transient_payment_refusal(error) is not None
        and TRANSIENT_PAYMENT_REASON_CODE not in text.lower()
    ):
        return f"{TRANSIENT_PAYMENT_REASON_CODE}: {text}"
    return text


#: Every fixed word a persisted failure text is graded by. A marker list that a grader matches
#: against ``processing_error`` must be here, or clearing an error would change its retry.
_GRADING_MARKERS = tuple(
    dict.fromkeys(
        (
            SelfSubjectEndpointCollisionError.reason_code,
            DEADLINE_REASON_CODE,
            QUOTA_REASON_CODE,
            TRANSIENT_PAYMENT_REASON_CODE,
            *BILLING_TEXT_MARKERS,
            *_BUDGET_REFUSAL_MARKERS,
            *_SESSION_WINDOW_REFUSAL_MARKERS,
            *CONTEXT_WINDOW_MARKERS,
            *_UNKNOWN_REMOTE_TIMEOUT_MARKERS,
            *_MANUAL_REVIEW_MARKERS,
            *_TERMINAL_ERROR_MARKERS,
            *_RETRYABLE_ERROR_MARKERS,
        )
    )
)
#: Whole error texts Menhir writes itself. They hold no message text, so they are kept.
_FIXED_ERROR_TEXTS = frozenset(
    {
        "deleted_by_user",
        "zero_extraction_reset",
        "pending_attempts_exhausted",
        "pending_transient_exhausted",
        *(
            f"{reset}{suffix}"
            for reset in (
                "lease_missing_reset",
                "lease_expired_reset",
                "orphaned_enriching_reset",
                "manual_lease_release",
                "worker_shutdown_release",
            )
            for suffix in ("", "_attempts_exhausted")
        ),
    }
)
CLEARED_ERROR_LABEL = "error text cleared"


def content_free_failure_text(text: str) -> str:
    """*text* reduced to the fixed words it is graded by, so it can quote no message (#895).

    Every grader of persisted text matches fixed words, so the reduced text gets the same grade
    and the same retry as the full one.
    """
    normalized = _normalize_error_text(text)
    if not normalized or normalized in _FIXED_ERROR_TEXTS:
        return text
    label = CLEARED_ERROR_LABEL
    if normalized.startswith(_FENCE_PREFIXES):
        prefix = normalized[: normalized.index(":") + 1]
        reason = _fence_reason_from_text(normalized)
        if reason in PERMANENT_FENCE_REASONS or reason in TRANSIENT_FENCE_REASONS:
            return f"{prefix} {reason}"
        label = f"{prefix} {label}"
    return "; ".join((label, *(marker for marker in _GRADING_MARKERS if marker in normalized)))


def classify_enrichment_failure(error: object | None, *, error_type: object | None = None) -> str:
    """Classify an enrichment failure as retryable, terminal, or manual review."""

    # No error and no type: nothing to grade. A bare type (error=None, error_type=...) is graded
    # below like any other failure, so a typed deadline or budget refusal is never requeued.
    if error is None and error_type is None:
        return "retryable"

    # Fence vetoes are graded by reason, before the marker lists: a reason such as "timeout" must
    # not be substring-graded. Retryable fence failures are requeued and bounded by
    # TRANSIENT_RETRY_CAP in menhir.services.scheduler_tasks_conflicts.py.
    fence_type = _fence_type_name(error)
    if fence_type is None and error_type is not None:
        bare = _normalize_error_type(None, error_type)
        if bare in _FENCE_TYPE_NAMES:
            fence_type = bare
    error_text = _normalize_error_text(error)
    if fence_type is not None or error_text.startswith(_FENCE_PREFIXES):
        reason = (
            str(getattr(error, "reason", None) or "")
            if isinstance(error, BaseException)
            else ""
        ) or _fence_reason_from_text(error_text)
        if reason in PERMANENT_FENCE_REASONS:
            return "manual_review"
        return "retryable"

    # A deterministic transport collision needs an operator decision, not another extraction.
    # Retry polling reads the persisted message; callers handling the exception may pass its type.
    # Give both forms precedence over transient words such as "refused" or "timeout".
    if (
        _normalize_error_type(error, error_type)
        == SelfSubjectEndpointCollisionError.__name__.lower()
        or SelfSubjectEndpointCollisionError.reason_code in _normalize_error_text(error)
    ):
        return "manual_review"

    # A hung episode must not be requeued (a retryable grade refunds the attempt and loops forever).
    if (
        _normalize_error_type(error, error_type) == EnrichmentDeadlineExceeded.__name__.lower()
        or DEADLINE_REASON_CODE in _normalize_error_text(error)
    ):
        return "manual_review"

    # Billing state (HTTP 402, or insufficient_quota 429): never retryable, and must not hit the "429" marker.
    # Exceptions are matched through their cause chain; persisted text by reason code/provider code.
    quota_text = _normalize_error_text(error)
    if (
        find_quota_exhaustion(error if isinstance(error, BaseException) else None) is not None
        or QUOTA_REASON_CODE in quota_text
        or billing_marker_in_text(quota_text)
    ):
        return "manual_review"

    # Checked BEFORE the transient-payment rule below and every marker list: a per-job overrun
    # raised while handling a transient 402 carries that 402 in its __context__, and must not be
    # graded by it. A budget message that happened to contain a retryable
    # marker would otherwise be requeued, and requeueing a deterministic overrun spends the
    # budget again to reach the same refusal.
    #
    # The session-window half is the exception, and it is not a loophole in that reasoning -- it
    # is a different fact. That refusal means "too many calls in the last N seconds", which stops
    # being true by itself. Retrying it is the correct response; parking it permanently is what
    # left real memories unrecallable while the condition that caused them had already passed.
    # The retry is deferred past the window in `retry_process_candidate`, so this does NOT
    # reduce to hammering the same exhausted window.
    if is_budget_refusal(error, error_type=error_type):
        if is_session_window_refusal(error, error_type=error_type):
            return "retryable"
        return "manual_review"

    # A 402 with a retry hint is throttling, like a 429 (the quota check above skips it).
    # The persisted form carries TRANSIENT_PAYMENT_REASON_CODE (see persisted_failure_text).
    if (
        find_transient_payment_refusal(error if isinstance(error, BaseException) else None) is not None
        or TRANSIENT_PAYMENT_REASON_CODE in quota_text
    ):
        return "retryable"

    if is_context_window_error_text(error):
        return "terminal"

    error_text = _normalize_error_text(error)
    if any(marker in error_text for marker in _UNKNOWN_REMOTE_TIMEOUT_MARKERS):
        return "manual_review"

    if is_graphiti_output_parse_error(error, error_type=error_type):
        return "manual_review"

    if any(marker in error_text for marker in _TERMINAL_ERROR_MARKERS):
        return "terminal"

    if any(marker in error_text for marker in _RETRYABLE_ERROR_MARKERS):
        return "retryable"

    if _normalize_error_type(error, error_type) in _RETRYABLE_TYPE_NAMES:
        return "retryable"

    # A blank message carries no signal: retry, but only after the type-based grades above.
    if not error_text:
        return "retryable"

    return "manual_review"
