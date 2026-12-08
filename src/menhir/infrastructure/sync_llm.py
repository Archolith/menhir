"""A synchronous chat seam for background jobs that need an `(system, user) -> str` callable.

The main LLM path (`LLMAdapter`) is async, but the perception consolidation runs synchronously on a
worker thread (`asyncio.to_thread`) and its `llm_complete` contract is sync. Rather than bridge the
async adapter per call, build a small synchronous OpenAI-compatible client from the chat provider
config (works for OpenAI and any OpenAI-compatible endpoint: local llama-server, etc.). Temperature
defaults > 0 because perception's k-sample self-consistency needs sampling diversity to be meaningful.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Mapping

from menhir.config import MemorySettings
from menhir.infrastructure.circuit_breaker import CircuitBreaker, CircuitOpenError
from menhir.infrastructure.observability import (
    complete_llm_usage_call,
    fail_llm_usage_call,
    start_llm_usage_call,
)
from menhir.infrastructure.openai_calls import create_chat_completion
from menhir.infrastructure.providers import (
    DEFAULT_REQUEST_TIMEOUT_S,
    ProviderConfig,
    ProviderKind,
)

logger = logging.getLogger(__name__)

SyncChat = Callable[[str, str], str]


def make_sync_chat(
    settings: MemorySettings, *, temperature: float = 0.7, max_tokens: int = 512,
    model: str | None = None, disable_reasoning: bool = False,
    extra_body: Mapping[str, Any] | None = None, timeout_s: float | None = None,
    breaker: CircuitBreaker | None = None,
) -> SyncChat | None:
    """Return a sync `(system, user) -> str` chat callable, or None when no usable chat provider is
    configured (missing api key / model). None lets callers disable the job rather than crash.
    `model` overrides only the model name (same provider api_key/base_url) — used to run a job on a
    stronger model than the global chat model without touching the rest of the stack.

    `disable_reasoning` asks the provider not to spend completion budget on reasoning. It rides in
    `extra_body`, which is passed through verbatim, so it is only meaningful on providers that accept
    it (OpenRouter) and is an error on those that do not (api.openai.com rejects an unknown
    `reasoning` field). Callers must therefore treat it as opt-in, never a default. Reasoning tokens
    are counted inside `max_tokens`, so disabling them buys content headroom as well as cost.

    `extra_body` is merged over the `disable_reasoning` body (it wins on a key collision), e.g. a
    local server's `chat_template_kwargs`. Empty/None adds nothing.

    `timeout_s` replaces the per-request timeout (None = DEFAULT_REQUEST_TIMEOUT_S), for a slow
    local server; SDK retries stay off either way.

    `breaker` is the LLM breaker for the same provider (#639): while it refuses, a call raises
    CircuitOpenError without a provider call, and a billing refusal seen here hard-opens it."""
    cfg = ProviderConfig.for_chat(settings)
    if not cfg.api_key or not cfg.chat_model:
        logger.info("sync chat seam unavailable: no api_key/chat_model for the configured provider")
        return None

    try:
        from openai import OpenAI
    except Exception:  # pragma: no cover - openai is a hard dep in prod
        logger.warning("sync chat seam unavailable: openai client not importable")
        return None

    model = model or cfg.chat_model
    client_holder: dict[str, Any] = {}
    client_init_lock = threading.Lock()

    def _resolve_client() -> Any:
        client = client_holder.get("client")
        if client is not None:
            return client
        # Multiple worker threads can enter the same lazily initialized seam at once. Keep the
        # lock scoped to construction only: requests using the resulting client remain concurrent.
        with client_init_lock:
            client = client_holder.get("client")
            if client is not None:
                return client
            base_url = cfg.base_url
            # Gated on the DECLARED provider, not on the base_url alone: an empty base_url on a
            # local config must never be handed to the OpenAI SDK, which resolves it to
            # https://api.openai.com/v1/ and ships namespace-scoped memory text off the host
            # before the 401 comes back.
            if cfg.kind is ProviderKind.LOCAL:
                if not base_url:
                    raise RuntimeError(
                        "sync chat seam will not fall back to the public OpenAI endpoint: the "
                        "configured chat provider is local and no local endpoint could be resolved"
                    )
            # CF-190: both must be explicit. The SDK defaults to a 600 s read timeout and 2 automatic
            # retries, so an unrefused-but-hung server holds this thread for ~30 minutes per call --
            # and this seam runs under `asyncio.to_thread`, so the stall is a consumed thread-pool
            # slot. `llm.py` states the policy for the async path: "fail fast -- don't block MCP on a
            # down server". Retries belong to the caller, which already implements its own bounded
            # retry loop; SDK-level retries would multiply that budget invisibly.
            client = OpenAI(
                api_key=cfg.api_key,
                base_url=base_url or None,
                timeout=DEFAULT_REQUEST_TIMEOUT_S if timeout_s is None else float(timeout_s),
                max_retries=0,
            )
            client_holder["client"] = client
            return client

    # Built once, outside the per-call path: an empty dict means the request is byte-identical
    # to before, so the default configuration cannot be perturbed by this option existing.
    body: dict[str, Any] = {"reasoning": {"enabled": False}} if disable_reasoning else {}
    body.update(extra_body or {})
    extra: dict[str, Any] = {"extra_body": body} if body else {}

    def _complete(system: str, user: str) -> str:
        if breaker is not None:
            refusal = breaker.refusal_snapshot()
            if refusal is not None:
                raise CircuitOpenError(
                    f"Circuit breaker open for {breaker.name}; sync chat not sent",
                    snapshot=refusal,
                )
        handle: Any = None

        def _announce() -> None:
            # Only for a call that is really sent: a replay-served answer costs nothing (#469).
            nonlocal handle
            handle = start_llm_usage_call(
                kind="chat",
                model=model,
                endpoint="chat.completions.create",
                operation="sync_chat",
            )

        try:
            client = _resolve_client()
            # 429 only; the CF-190 fail-fast bounds above still govern hangs and 5xx.
            resp = create_chat_completion(
                client.chat.completions.create,
                {
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    **extra,
                },
                base_url=cfg.base_url,
                label="sync_chat",
                on_send=_announce,
            )
        except Exception as exc:
            if handle is not None:
                fail_llm_usage_call(handle, exc)
            if breaker is not None:
                breaker.report_quota_refusal_threadsafe(exc)
            raise
        if handle is not None:
            complete_llm_usage_call(handle, result=resp)
        choices = getattr(resp, "choices", None)
        if not choices:
            return ""
        return (choices[0].message.content or "").strip()

    return _complete
