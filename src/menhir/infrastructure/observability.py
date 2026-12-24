"""Optional Langfuse wiring for OpenAI-compatible clients."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar, Token
from dataclasses import dataclass
import logging
import re
from time import perf_counter
from typing import Any, Callable
from urllib.parse import urlparse
from uuid import uuid4

import httpx
import openai
from openai import AsyncOpenAI

from menhir.config import MemorySettings
from menhir.infrastructure.dns_cache import CachingDNSTransport
from menhir.infrastructure.finish_in_thread import finish_in_thread
from menhir.infrastructure.graphiti_replay_serving import (
    attach_received_answer,
    replay_context_bound,
    trip_network,
)
from menhir.infrastructure.openai_rate_limit import (
    acall_with_rate_limit_backoff,
    find_quota_exhaustion,
    provider_error_code,
)

logger = logging.getLogger(__name__)

try:
    from langfuse.openai import AsyncOpenAI as LangfuseAsyncOpenAI
except ModuleNotFoundError:  # pragma: no cover - optional dependency
    LangfuseAsyncOpenAI = None  # type: ignore[assignment]


@dataclass(frozen=True)
class LLMUsageEvent:
    """One observed LLM endpoint invocation."""

    kind: str
    phase: str
    model: str | None = None
    endpoint: str | None = None
    operation: str | None = None
    call_id: str | None = None
    duration_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None
    reasoning_output_tokens: int | None = None
    #: Subset of input_tokens written to the provider cache (billed above the plain input rate).
    cache_write_input_tokens: int | None = None
    #: Billing tier the provider reports on the response (e.g. "flex", "default").
    service_tier: str | None = None
    provider_usage: dict[str, Any] | None = None
    error: str | None = None
    #: Content-free failure label (``provider_error_code``), persisted where ``error`` is redacted.
    error_code: str | None = None
    #: This call is being MEASURED, not governed: a budget callback must count it and let it
    #: proceed rather than refusing it (CF-234). Set by the announcement site, never inferred, so
    #: a surface that does not opt in keeps whatever enforcement it has today.
    report_only: bool = False


@dataclass(frozen=True)
class LLMCallHandle:
    """Correlation state for one instrumented provider-client call."""

    call_id: str
    kind: str
    model: str | None
    endpoint: str | None
    operation: str | None
    started_at: float
    report_only: bool = False


LLMUsageCallback = Callable[[LLMUsageEvent], None]
_llm_usage_callback: ContextVar[LLMUsageCallback | None] = ContextVar(
    "menhir_llm_usage_callback",
    default=None,
)
_llm_operation_label: ContextVar[str | None] = ContextVar(
    "menhir_llm_operation_label",
    default=None,
)
_default_llm_usage_callback: LLMUsageCallback | None = None


def set_llm_usage_callback(callback: LLMUsageCallback | None) -> Token[LLMUsageCallback | None]:
    """Install a request-scoped callback for LLM usage instrumentation."""

    return _llm_usage_callback.set(callback)


def reset_llm_usage_callback(token: Token[LLMUsageCallback | None]) -> None:
    """Reset the request-scoped LLM usage callback to a previous token."""

    _llm_usage_callback.reset(token)


def set_llm_operation_label(label: str | None) -> Token[str | None]:
    """Install a request-scoped operation label (for example Graphiti ``prompt_name``)."""

    normalized = label.strip() if isinstance(label, str) and label.strip() else None
    return _llm_operation_label.set(normalized)


def reset_llm_operation_label(token: Token[str | None]) -> None:
    """Reset the request-scoped LLM operation label to its previous token."""

    _llm_operation_label.reset(token)


def set_default_llm_usage_callback(callback: LLMUsageCallback | None) -> None:
    """Install the process-wide sink used outside an episode-scoped callback."""

    global _default_llm_usage_callback
    _default_llm_usage_callback = callback


class LlmUsageControlSignal(Exception):
    """Raised BY a usage callback to REFUSE the call it is being notified about.

    The emitter below swallows exceptions from usage callbacks, and that is correct for what it
    was written for: an instrumentation fault must never take down the caller it is observing.
    But a budget REFUSAL is not an instrumentation fault -- it is a control decision whose entire
    purpose is to affect the caller, and the blanket `except Exception` swallowed it identically.

    That made CF-79's per-job reservation ineffective in production: `_record_episode_llm_usage`
    raised, this module logged it at DEBUG, and the call proceeded -- which is precisely the
    "counts and warns, never stops a call" behaviour CF-79 was filed about, one layer further
    down than anyone looked.

    Opting in explicitly, rather than narrowing the `except` to a specific type, keeps the
    original principle intact: anything a callback raises by ACCIDENT is still swallowed, and
    only a signal deliberately declaring itself control flow propagates.
    """


def _emit_llm_usage_event(
    kind: str,
    *,
    phase: str,
    model: str | None = None,
    endpoint: str | None = None,
    operation: str | None = None,
    call_id: str | None = None,
    duration_ms: int | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    total_tokens: int | None = None,
    cached_input_tokens: int | None = None,
    reasoning_output_tokens: int | None = None,
    cache_write_input_tokens: int | None = None,
    service_tier: str | None = None,
    provider_usage: dict[str, Any] | None = None,
    error: str | None = None,
    error_code: str | None = None,
    report_only: bool = False,
) -> None:
    callback = _llm_usage_callback.get() or _default_llm_usage_callback
    if callback is None:
        return
    try:
        callback(
            LLMUsageEvent(
                kind=kind,
                phase=phase,
                model=model,
                endpoint=endpoint,
                operation=operation,
                call_id=call_id,
                duration_ms=duration_ms,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=total_tokens,
                cached_input_tokens=cached_input_tokens,
                reasoning_output_tokens=reasoning_output_tokens,
                cache_write_input_tokens=cache_write_input_tokens,
                service_tier=service_tier,
                provider_usage=provider_usage,
                error=error,
                error_code=error_code,
                report_only=report_only,
            )
        )
    except LlmUsageControlSignal:
        # A deliberate refusal, not a fault. It MUST reach the caller -- swallowing it is what
        # left CF-79's reservation unable to stop anything.
        raise
    except Exception:  # pragma: no cover - instrumentation must not affect callers
        logger.debug(
            "LLM usage callback failed for kind=%s phase=%s endpoint=%s",
            kind,
            phase,
            endpoint,
            exc_info=True,
        )


#: Content-free provider tier identifier (e.g. "flex", "default").
_SERVICE_TIER_SHAPE = re.compile(r"[A-Za-z0-9_.-]{1,32}")


def _value(source: Any, *names: str) -> Any:
    for name in names:
        if isinstance(source, dict) and name in source:
            return source[name]
        value = getattr(source, name, None)
        if value is not None:
            return value
    return None


def _nonnegative_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if parsed >= 0 else None


def _usage_dict(usage: Any) -> dict[str, Any] | None:
    if usage is None:
        return None
    if isinstance(usage, dict):
        payload = dict(usage)
    elif hasattr(usage, "model_dump"):
        payload = usage.model_dump(exclude_none=True)
    elif hasattr(usage, "__dict__"):
        payload = {name: value for name, value in vars(usage).items() if value is not None}
    else:
        payload = {}
    if not payload:
        payload = {
            name: value
            for name in (
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "input_tokens",
                "output_tokens",
                "promptTokenCount",
                "candidatesTokenCount",
                "totalTokenCount",
            )
            if (value := getattr(usage, name, None)) is not None
        }
    return payload or None


def _normalized_usage(usage: Any) -> dict[str, Any]:
    """Normalize common OpenAI-style (snake_case and camelCase) usage shapes without estimating."""

    raw = _usage_dict(usage)
    if raw is None:
        return {}
    prompt_details = _value(usage, "prompt_tokens_details", "input_tokens_details") or {}
    completion_details = _value(usage, "completion_tokens_details", "output_tokens_details") or {}
    input_tokens = _nonnegative_int(_value(usage, "prompt_tokens", "input_tokens", "promptTokenCount"))
    output_tokens = _nonnegative_int(
        _value(usage, "completion_tokens", "output_tokens", "candidatesTokenCount")
    )
    total_tokens = _nonnegative_int(_value(usage, "total_tokens", "totalTokenCount"))
    if total_tokens is None and input_tokens is not None and output_tokens is not None:
        total_tokens = input_tokens + output_tokens
    cached_input_tokens = _nonnegative_int(
        _value(usage, "prompt_cache_hit_tokens", "cachedContentTokenCount")
    )
    if cached_input_tokens is None:
        cached_input_tokens = _nonnegative_int(_value(prompt_details, "cached_tokens"))
    reasoning_output_tokens = _nonnegative_int(_value(usage, "thoughtsTokenCount"))
    if reasoning_output_tokens is None:
        reasoning_output_tokens = _nonnegative_int(_value(completion_details, "reasoning_tokens"))
    cache_write_input_tokens = _nonnegative_int(_value(prompt_details, "cache_write_tokens"))
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "cached_input_tokens": cached_input_tokens,
        "reasoning_output_tokens": reasoning_output_tokens,
        "cache_write_input_tokens": cache_write_input_tokens,
        "provider_usage": raw,
    }


def start_llm_usage_call(
    *,
    kind: str,
    model: str | None,
    endpoint: str | None,
    operation: str | None = None,
    report_only: bool = False,
) -> LLMCallHandle:
    """Announce a call. ``report_only`` asks a budget callback to count it, not refuse it.

    Carried on the handle so the completed/failed phases report it identically -- a call that was
    measured at reservation must not appear governed at completion.
    """
    handle = LLMCallHandle(
        call_id=uuid4().hex,
        kind=kind,
        model=model,
        endpoint=endpoint,
        operation=operation,
        started_at=perf_counter(),
        report_only=report_only,
    )
    _emit_llm_usage_event(
        kind,
        phase="started",
        model=model,
        endpoint=endpoint,
        operation=operation,
        call_id=handle.call_id,
        report_only=report_only,
    )
    return handle


def complete_llm_usage_call(
    handle: LLMCallHandle,
    *,
    result: Any = None,
    usage: Any = None,
) -> None:
    clear_provider_auth_failure()
    clear_provider_quota_exhaustion(handle.kind)
    # Per kind, not every subject: with separate chat and embedding providers, a chat success
    # says nothing about the embedding credential, and resolving it re-opened the row as a
    # new incident on the next embedding failure, so an ack could never hold (#488 F3).
    _notify_provider_warning("resolve", "provider_auth", handle.kind)
    _notify_provider_warning("resolve", "provider_billing", handle.kind)
    try:
        normalized = _normalized_usage(usage if usage is not None else _value(result, "usage"))
        service_tier = _value(result, "service_tier") if result is not None else None
        if not (isinstance(service_tier, str) and _SERVICE_TIER_SHAPE.fullmatch(service_tier)):
            service_tier = None
        _emit_llm_usage_event(
            handle.kind,
            phase="completed",
            model=handle.model,
            endpoint=handle.endpoint,
            operation=handle.operation,
            call_id=handle.call_id,
            duration_ms=int((perf_counter() - handle.started_at) * 1000),
            service_tier=service_tier,
            **normalized,
            report_only=handle.report_only,
        )
    except LlmUsageControlSignal:
        # CF-227 taught the EMITTER to let a refusal through; this handler is the emitter's own
        # caller, and a blanket `except Exception` here re-swallows exactly what that fix released.
        # Re-emitting instead would also call the budget callback a second time for one LLM call.
        raise
    except Exception:  # pragma: no cover - instrumentation must not affect callers
        logger.debug("Could not normalize LLM usage for call_id=%s", handle.call_id, exc_info=True)
        _emit_llm_usage_event(
            handle.kind,
            phase="completed",
            model=handle.model,
            endpoint=handle.endpoint,
            operation=handle.operation,
            call_id=handle.call_id,
            duration_ms=int((perf_counter() - handle.started_at) * 1000),
            report_only=handle.report_only,
        )


#: Serve-only sink with ``record(kind, subject)`` / ``resolve(kind, subject|None)``. None keeps
#: the in-memory-only behaviour (CLI, bridge processes, tests).
_provider_warning_sink: Any = None


def set_provider_warning_sink(sink: Any) -> None:
    global _provider_warning_sink
    _provider_warning_sink = sink


def _notify_provider_warning(action: str, kind: str, subject: str | None) -> None:
    sink = _provider_warning_sink
    if sink is None:
        return
    try:
        if action == "record":
            sink.record(kind, subject or "")
        else:
            sink.resolve(kind, subject)
    except Exception:  # noqa: BLE001 - never raised into the LLM call path
        logger.warning("operator warning sink failed (%s %s)", action, kind, exc_info=True)


@dataclass(frozen=True)
class ProviderAuthFailure:
    """The most recent credential rejection from an LLM provider, process-wide."""

    kind: str
    endpoint: str | None
    model: str | None
    at: str  # ISO-8601 UTC
    detail: str

    def summary(self) -> str:
        return (
            f"the LLM provider rejected our credentials at {self.at} on {self.endpoint or self.kind}"
            f"{f' ({self.model})' if self.model else ''}: {self.detail}"
        )


_provider_auth_failure: ProviderAuthFailure | None = None

_AUTH_ERROR_MARKERS = (
    "invalid_api_key",
    "incorrect api key",
    "authenticationerror",
    "error code: 401",
    "error code: 403",
    "unauthorized",
)


def is_provider_auth_error(error: BaseException) -> bool:
    """True when ``error`` is the provider refusing our credentials (401/403), not a transport fault.

    Matched on the exception class name and message rather than an SDK type so the seam does
    not import a specific provider SDK's exception hierarchy.
    """

    status = getattr(error, "status_code", None)
    if status in (401, 403):
        return True
    text = f"{type(error).__name__}: {error}".lower()
    return any(marker in text for marker in _AUTH_ERROR_MARKERS)


def record_provider_auth_failure(handle: LLMCallHandle, error: BaseException) -> None:
    global _provider_auth_failure
    from datetime import datetime, timezone

    detail = str(error).strip().splitlines()[0][:200] if str(error).strip() else type(error).__name__
    _provider_auth_failure = ProviderAuthFailure(
        kind=handle.kind,
        endpoint=handle.endpoint,
        model=handle.model,
        at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        detail=detail,
    )
    _notify_provider_warning("record", "provider_auth", handle.kind)


def clear_provider_auth_failure() -> None:
    global _provider_auth_failure
    _provider_auth_failure = None


def last_provider_auth_failure() -> ProviderAuthFailure | None:
    """Return the standing credential rejection, or None once a call has succeeded since."""

    return _provider_auth_failure


@dataclass(frozen=True)
class ProviderQuotaExhaustion:
    """The most recent billing refusal (HTTP 402, or a billing-coded 429/4xx) from an LLM provider, process-wide."""

    kind: str
    endpoint: str | None
    model: str | None
    at: str  # ISO-8601 UTC
    status: int | None = None

    def summary(self) -> str:
        status = f" (HTTP {self.status})" if self.status is not None else ""
        return (
            f"provider_quota_exhausted: the LLM provider refused for billing{status} at "
            f"{self.at} on {self.endpoint or self.kind}{f' ({self.model})' if self.model else ''}"
        )


_provider_quota_exhaustion: ProviderQuotaExhaustion | None = None


def record_provider_quota_exhaustion(handle: LLMCallHandle, status: int | None = None) -> None:
    global _provider_quota_exhaustion
    from datetime import datetime, timezone

    _provider_quota_exhaustion = ProviderQuotaExhaustion(
        kind=handle.kind,
        endpoint=handle.endpoint,
        model=handle.model,
        at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        status=status,
    )
    _notify_provider_warning("record", "provider_billing", handle.kind)


def clear_provider_quota_exhaustion(kind: str | None = None) -> None:
    """Clear the standing quota flag; a given ``kind`` clears it only if that kind recorded it."""
    global _provider_quota_exhaustion
    standing = _provider_quota_exhaustion  # one read: calls finish on several threads
    if kind is None or (standing is not None and standing.kind == kind):
        _provider_quota_exhaustion = None


def last_provider_quota_exhaustion() -> ProviderQuotaExhaustion | None:
    return _provider_quota_exhaustion


def fail_llm_usage_call(handle: LLMCallHandle, error: BaseException) -> None:
    if is_provider_auth_error(error):
        record_provider_auth_failure(handle, error)
    quota_error = find_quota_exhaustion(error)
    if quota_error is not None:
        record_provider_quota_exhaustion(handle, quota_error.status_code)
    _emit_llm_usage_event(
        handle.kind,
        phase="failed",
        model=handle.model,
        endpoint=handle.endpoint,
        operation=handle.operation,
        call_id=handle.call_id,
        duration_ms=int((perf_counter() - handle.started_at) * 1000),
        error=str(error),
        error_code=provider_error_code(error),
        report_only=handle.report_only,
    )


async def astart_llm_usage_call(
    *,
    kind: str,
    model: str | None,
    endpoint: str | None,
    operation: str | None = None,
    report_only: bool = False,
) -> LLMCallHandle:
    """``start_llm_usage_call`` for async callers: the usage callback writes on a worker thread.

    A refusal still raises before the call is made. A cancel that arrives during the write is
    raised after it, with a failed event for the call that was announced but never sent.
    """
    handle, cancelled = await finish_in_thread(
        start_llm_usage_call,
        kind=kind,
        model=model,
        endpoint=endpoint,
        operation=operation,
        report_only=report_only,
    )
    if cancelled is not None:
        await afail_llm_usage_call(handle, cancelled)
        raise cancelled
    return handle


async def acomplete_llm_usage_call(handle: LLMCallHandle, *, result: object = None) -> None:
    """``complete_llm_usage_call`` for async callers, finished even when the caller is cancelled.

    A cancel that arrives during the write carries ``result``, so a paid answer can still be kept.
    """
    _, cancelled = await finish_in_thread(complete_llm_usage_call, handle, result=result)
    if cancelled is not None:
        attach_received_answer(cancelled, result)
        raise cancelled


async def afail_llm_usage_call(handle: LLMCallHandle, error: BaseException) -> None:
    """``fail_llm_usage_call`` for async callers, which re-raise ``error`` afterwards.

    A cancel during the write is raised only when ``error`` is not already one.
    """
    if isinstance(error, GeneratorExit):  # a coroutine being closed may not await
        fail_llm_usage_call(handle, error)
        return
    _, cancelled = await finish_in_thread(fail_llm_usage_call, handle, error)
    if cancelled is not None and not isinstance(error, asyncio.CancelledError):
        raise cancelled


class _InstrumentedEndpoint:
    """Generic instrumented wrapper for any OpenAI-compatible async endpoint."""

    def __init__(
        self, inner: Any, *, event_type: str, endpoint: str, retry_rate_limits: bool = False
    ) -> None:
        self._inner = inner
        self._event_type = event_type
        self._endpoint = endpoint
        self._retry_rate_limits = retry_rate_limits

    async def create(self, *args: Any, **kwargs: Any) -> Any:
        trip_network(self._endpoint)  # replay verify: nothing may leave the process
        model = kwargs.get("model")
        operation = (
            (_llm_operation_label.get() or self._endpoint)
            if self._event_type == "chat"
            else self._endpoint
        )
        handle = await astart_llm_usage_call(
            kind=self._event_type,
            model=model,
            endpoint=self._endpoint,
            operation=operation,
        )
        try:
            if self._retry_rate_limits:
                result = await acall_with_rate_limit_backoff(
                    lambda: self._inner.create(*args, **kwargs), label=self._endpoint
                )
            else:
                result = await self._inner.create(*args, **kwargs)
        except BaseException as exc:
            # BaseException because asyncio.CancelledError is one: a call cancelled in flight
            # (siblings of an aborting episode) otherwise emits no terminal event, so the
            # per-job reservation taken at "started" has no matching usage row. Safe during
            # cancellation: the budget callback reserves only on "started", and we re-raise.
            await afail_llm_usage_call(handle, exc)
            raise
        await acomplete_llm_usage_call(handle, result=result)
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _InstrumentedNamespace:
    def __init__(self, inner: Any) -> None:
        self._inner = inner
        completions = getattr(inner, "completions", None)
        if completions is not None:
            self.completions = _InstrumentedEndpoint(completions, event_type="chat", endpoint="chat.completions.create")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _CachingEmbeddingsEndpoint:
    """Cache-aware wrapper for embeddings.create() per M6 Phase 4."""

    def __init__(self, inner: Any, cache: Any) -> None:
        self._inner = inner
        self._cache = cache

    async def create(self, *args: Any, **kwargs: Any) -> Any:
        # Extract input texts from the OpenAI embeddings contract
        input_val = kwargs.get("input") or (args[0] if args else None)
        # Cache keys describe default-size vectors only.
        if (
            input_val is None or self._cache is None or kwargs.get("dimensions") is not None
            or replay_context_bound()  # replay never reads or fills the embedding cache
        ):
            return await self._inner.create(*args, **kwargs)

        # Normalize to list
        if isinstance(input_val, str):
            texts = [input_val]
        elif isinstance(input_val, list):
            texts = list(input_val)
        else:
            return await self._inner.create(*args, **kwargs)

        # Check cache for each text (model-aware key)
        model = kwargs.get("model", "")
        cached_vectors: dict[int, list[float]] = {}
        miss_indices: list[int] = []
        miss_texts: list[str] = []
        for i, text in enumerate(texts):
            vec = self._cache.get(text, model=model)
            if vec is not None:
                cached_vectors[i] = vec
            else:
                miss_indices.append(i)
                miss_texts.append(text)

        # All hits — build synthetic response
        if not miss_texts:
            return self._build_response(texts, cached_vectors, kwargs.get("model", ""))

        # Call upstream for misses only
        miss_kwargs = dict(kwargs)
        miss_kwargs["input"] = miss_texts if len(miss_texts) > 1 else miss_texts[0]
        upstream_result = await self._inner.create(**miss_kwargs)

        # Extract vectors from upstream and cache them
        try:
            upstream_data = upstream_result.data if hasattr(upstream_result, "data") else []
            seen_positions: set[int] = set()
            for j, item in enumerate(upstream_data):
                vec = item.embedding if hasattr(item, "embedding") else item.get("embedding") if isinstance(item, dict) else None
                # CF-191: map by the `index` the embeddings contract returns, NOT by arrival
                # position. The field exists precisely because response order is not guaranteed,
                # and a reorder preserves the COUNT -- so the length guard below cannot see it.
                # Mis-mapping here caches a text against another text's vector permanently and
                # hands the caller mismatched embeddings, with nothing downstream to detect it.
                reported = item.index if hasattr(item, "index") else (
                    item.get("index") if isinstance(item, dict) else None
                )
                position = j if reported is None else reported
                if not isinstance(position, int) or not (0 <= position < len(miss_texts)):
                    logger.warning(
                        "Embedding cache: upstream item %d reported out-of-range index %r for a "
                        "batch of %d; skipping it rather than guessing a text",
                        j, reported, len(miss_texts),
                    )
                    continue
                if position in seen_positions:
                    logger.warning(
                        "Embedding cache: upstream returned index %d more than once; skipping "
                        "the duplicate rather than overwriting", position,
                    )
                    continue
                if vec is not None:
                    seen_positions.add(position)
                    self._cache.set(miss_texts[position], list(vec), model=model)
                    cached_vectors[miss_indices[position]] = list(vec)
        except (AttributeError, TypeError, IndexError):
            logger.debug("Embedding cache: failed to extract/cache upstream vectors", exc_info=True)

        if len(cached_vectors) != len(texts):
            logger.warning(
                "Embedding cache: upstream returned %d of %d requested vectors; "
                "returning the upstream response unmodified rather than synthesising gaps",
                len(cached_vectors), len(texts),
            )
            return upstream_result

        # If we had no cache hits, just return upstream directly (preserves exact contract)
        if len(miss_indices) == len(texts):
            return upstream_result

        # Rebuild merged response
        return self._build_response(texts, cached_vectors, kwargs.get("model", ""), upstream_result)

    def _build_response(self, texts: list[str], vectors: dict[int, list[float]], model: str, upstream: Any = None) -> Any:
        """Build a response matching the OpenAI embeddings contract."""
        try:
            from types import SimpleNamespace
            data = []
            for i in range(len(texts)):
                vec = vectors.get(i, [])
                data.append(SimpleNamespace(embedding=vec, index=i, object="embedding"))
            usage = SimpleNamespace(prompt_tokens=0, total_tokens=0)
            if upstream and hasattr(upstream, "usage"):
                usage = upstream.usage
            return SimpleNamespace(data=data, model=model or "", object="list", usage=usage)
        except (AttributeError, TypeError):
            logger.debug("Embedding cache: failed to build synthetic response", exc_info=True)
            raise

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


class _InstrumentedAsyncOpenAI:
    def __init__(self, inner: Any, *, embedding_cache: Any = None) -> None:
        self._inner = inner
        chat = getattr(inner, "chat", None)
        if chat is not None:
            self.chat = _InstrumentedNamespace(chat)
        embeddings = getattr(inner, "embeddings", None)
        if embeddings is not None:
            # Embeddings retry 429s here: Graphiti's embedder calls this client directly and no
            # caller retries. Chat does not -- the Graphiti proxy and providers retry their own.
            instrumented = _InstrumentedEndpoint(
                embeddings, event_type="embedding", endpoint="embeddings.create", retry_rate_limits=True
            )
            if embedding_cache is not None:
                self.embeddings = _CachingEmbeddingsEndpoint(instrumented, embedding_cache)
            else:
                self.embeddings = instrumented
        responses = getattr(inner, "responses", None)
        if responses is not None:
            self.responses = _InstrumentedEndpoint(responses, event_type="response", endpoint="responses.create")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def langfuse_enabled(settings: MemorySettings) -> bool:
    """Return True when Langfuse credentials are configured."""

    return bool(
        settings.langfuse_host
        and settings.langfuse_public_key
        and settings.langfuse_secret_key
    )


def _should_bypass_local_auth(base_url: str) -> bool:
    parsed = urlparse(base_url or "")
    if parsed.scheme not in {"http", "https"}:
        return False
    hostname = (parsed.hostname or "").lower()
    return hostname in {"127.0.0.1", "localhost"}


class _LocalAsyncOpenAI(AsyncOpenAI):
    @property
    def auth_headers(self) -> dict[str, str]:
        return {}


def _build_http_client(base_url: str) -> httpx.AsyncClient:
    """The client's httpx client; both kinds resolve hostnames through the shared DNS cache (#409)."""
    if not _should_bypass_local_auth(base_url):
        # The SDK's own defaults (timeout, connection limits, redirects); only resolution changes.
        return openai.DefaultAsyncHttpxClient(
            transport=CachingDNSTransport(limits=openai.DEFAULT_CONNECTION_LIMITS)
        )

    async def _strip_auth(request: httpx.Request) -> None:
        request.headers.pop("Authorization", None)

    return httpx.AsyncClient(event_hooks={"request": [_strip_auth]}, transport=CachingDNSTransport())


class _NoSdkRateLimitRetry:
    """The SDK retries 429s (twice by default) before our backoff sees them, unlogged and even
    for insufficient_quota. Every caller of this builder wraps 429s in openai_rate_limit, so the
    SDK skips 429 only; 408/409/5xx/connection/timeout retries stay, since callers rely on them."""

    def _should_retry(self, response: httpx.Response) -> bool:
        if response.status_code == 429:
            return False
        return super()._should_retry(response)  # type: ignore[misc]


_no_429_retry_classes: dict[type, type] = {}


def _without_sdk_429_retry(client_cls: Any) -> Any:
    """``client_cls`` with SDK 429 retry off; anything not an AsyncOpenAI subclass is unchanged."""
    if not (isinstance(client_cls, type) and issubclass(client_cls, openai.AsyncOpenAI)):
        return client_cls
    if issubclass(client_cls, _NoSdkRateLimitRetry):
        return client_cls
    cls = _no_429_retry_classes.get(client_cls)
    if cls is None:
        cls = type(client_cls.__name__, (_NoSdkRateLimitRetry, client_cls), {})
        _no_429_retry_classes[client_cls] = cls
    return cls


def build_async_openai_client(
    *,
    base_url: str,
    api_key: str,
    settings: MemorySettings,
    embedding_cache: Any = None,
    request_timeout_s: float | None = None,
) -> Any:
    """Build an AsyncOpenAI-compatible client with optional Langfuse tracing and embedding cache."""
    http_client = _build_http_client(base_url)
    client_cls: type[AsyncOpenAI] = _without_sdk_429_retry(
        _LocalAsyncOpenAI if _should_bypass_local_auth(base_url) else AsyncOpenAI
    )
    client_kwargs: dict[str, Any] = {"base_url": base_url, "api_key": api_key, "http_client": http_client}
    if request_timeout_s is not None:
        client_kwargs["timeout"] = request_timeout_s

    if not langfuse_enabled(settings):
        client: Any = client_cls(**client_kwargs)
        return _InstrumentedAsyncOpenAI(client, embedding_cache=embedding_cache)

    if LangfuseAsyncOpenAI is None:
        logger.warning(
            "Langfuse credentials are configured but langfuse is not installed; "
            "falling back to plain AsyncOpenAI"
        )
        client = client_cls(**client_kwargs)
        return _InstrumentedAsyncOpenAI(client, embedding_cache=embedding_cache)

    if _should_bypass_local_auth(base_url):
        logger.debug(
            "Langfuse tracing skipped for local endpoint %s — "
            "LangfuseAsyncOpenAI is not used with localhost targets",
            base_url,
        )
        client = client_cls(**client_kwargs)
        return _InstrumentedAsyncOpenAI(client, embedding_cache=embedding_cache)

    client = _without_sdk_429_retry(LangfuseAsyncOpenAI)(**client_kwargs)
    return _InstrumentedAsyncOpenAI(client, embedding_cache=embedding_cache)
