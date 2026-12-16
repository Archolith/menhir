"""LLM/embeddings adapter for scheduler-managed llama.cpp endpoints."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from menhir.config import MemorySettings
from menhir.infrastructure.llm_prompts import (
    _COMPRESS_SYSTEM_PROMPT,
    _CONTRADICTION_SYSTEM_PROMPT,
    _IDENTITY_JUDGMENT_SYSTEM_PROMPT,
    _REHYDRATE_SYSTEM_PROMPT,
    _UNTRUSTED_DATA_NOTICE,
    _escape_prompt_data,
    _memory_node_prompt,
    _tagged_prompt_data,
    build_compression_prompt,
    build_contradiction_prompt,
    build_derived_rederive_prompt,
    build_edge_fact_repair_prompt,
    build_identity_judgment_prompt,
    build_rehydration_prompt,
)
from menhir.infrastructure.observability import LlmUsageControlSignal
from menhir.infrastructure.openai_rate_limit import (
    describe_provider_error,
    find_provider_status_error,
    rate_limit_category,
)
from menhir.infrastructure.providers import (
    ChatBackend,
    ProviderConfig,
    ProviderRuntimeDependencies,
    build_chat_backend,
)
_COMPRESS_MAX_RETRIES = 8
_COMPRESS_RETRY_BASE_DELAY = 2.0
#: 4xx statuses that can succeed on a later attempt: request timeout and conflict (429 is handled
#: before this by the rate-limit layer).
_RETRYABLE_4XX = frozenset({408, 409})
# Verdict calls answer in a word or a small JSON object, but on reasoning models max_tokens also covers
# hidden reasoning: at 64 tokens most identity-judge calls ended empty (#203). The answer stays short;
# this is headroom, not a longer output.
_VERDICT_MAX_TOKENS = 1024

_THINKING_TAG_RE = re.compile(r"<think>.*?</think>", re.DOTALL)

logger = logging.getLogger(__name__)


def _leading_verdict(raw: str) -> str:
    """Return the first alphabetic verdict token, tolerating trailing punctuation only."""
    match = re.match(r"\s*([A-Za-z]+)", raw or "")
    return match.group(1).upper() if match else ""


def _strip_thinking_tags(text: str) -> str:
    """Remove leaked reasoning blocks and normalize leftover whitespace."""
    stripped = _THINKING_TAG_RE.sub(" ", text)
    stripped = stripped.replace("<think>", " ").replace("</think>", " ")
    return " ".join(stripped.split())


@dataclass
class LLMAdapter:
    """Configuration holder for LLM + embedder endpoints."""

    base_url: str
    api_key: str
    chat_model: str
    embed_model: str
    backend: ChatBackend | None = None
    provider_kind: str | None = None  # ProviderKind as string (metadata; NOT the /no_think gate)
    dependencies: ProviderRuntimeDependencies = field(default_factory=ProviderRuntimeDependencies)

    def _wants_no_think(self) -> bool:
        """True when the chat model is a Qwen3-family model whose extended reasoning must be
        suppressed with the `/no_think` prompt token. Gated on the MODEL NAME, not the provider
        kind — ProviderKind has no 'qwen' member (local/openai/anthropic), and Qwen runs
        under kind 'local' here, so a kind-based gate would silently never fire."""
        return "qwen" in (self.chat_model or "").lower()

    @classmethod
    def from_settings(cls, settings: MemorySettings) -> "LLMAdapter":
        provider = ProviderConfig.for_chat(settings)
        return cls(
            base_url=provider.base_url,
            api_key=provider.api_key,
            chat_model=provider.chat_model,
            embed_model=provider.embed_model,
            backend=build_chat_backend(settings, provider=provider),
            provider_kind=str(provider.kind),  # Gate /no_think on provider kind
        )

    def chat_model_name(self) -> str:
        """Return chat model id for compatibility with tests."""
        return self.chat_model

    def embed_model_name(self) -> str:
        """Return embedding model id for compatibility with tests."""
        return self.embed_model

    async def _chat_text(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        operation: str,
        max_tokens: int = 256,
        temperature: float = 0.3,
        max_retries: int = _COMPRESS_MAX_RETRIES,
        retry_base_delay_s: float = _COMPRESS_RETRY_BASE_DELAY,
        retry_sleep: Callable[[float], Awaitable[None]] | None = None,
        raise_call_failures: bool = False,
    ) -> str | None:
        """Run a single-text chat prompt with exponential backoff retry handling.

        A failed call returns None unless ``raise_call_failures`` is set: then the provider
        exception is re-raised so the caller can tell an outage from an empty answer (#874).
        """
        if not user_prompt.strip():
            return None

        backend = self.backend
        if backend is None:
            backend = build_chat_backend(MemorySettings.from_env(), dependencies=self.dependencies)
        last_error: Exception | None = None
        sleep = retry_sleep or self.dependencies.retry_sleep

        for attempt in range(max_retries + 1):
            try:
                raw = await backend.create_chat_completion(
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    operation=operation,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                result = _strip_thinking_tags(raw).strip()
                if not result:
                    # Distinguishes a starved or refused completion from a failed call (#203).
                    logger.warning(
                        "LLM %s returned an empty completion (max_tokens=%d); a reasoning model "
                        "may have spent the whole budget before answering",
                        operation,
                        max_tokens,
                    )
                    return None
                return result
            except asyncio.CancelledError:
                raise
            except LlmUsageControlSignal:
                # CF-235. A budget refusal is a DECISION, not a provider fault: retrying it is
                # the one response guaranteed to be wrong, and returning None reports "the model
                # was unavailable" to a judge that then routes the merge to conflict. Same shape
                # as CF-227 and CF-231 -- the third place in this codebase where a control signal
                # met a handler written for faults.
                raise
            except TimeoutError as exc:
                logger.warning(
                    "LLM %s timed out; not retrying: %s", operation, describe_provider_error(exc)
                )
                if raise_call_failures:
                    raise
                return None
            except Exception as exc:
                category = rate_limit_category(exc)
                if category is not None:
                    # CF-262. Provider 429s belong to the inner rate-limit backoff: it already
                    # retried throttling and stops at once on quota. Retrying here multiplied
                    # requests (about 9x6) and retried billing states.
                    logger.error(
                        "LLM %s hit a provider 429 (%s); not retrying in the outer loop: %s",
                        operation,
                        category,
                        describe_provider_error(exc),
                    )
                    if raise_call_failures:
                        raise
                    return None
                # CF-262 F2. A 4xx other than timeout/conflict (auth, bad request, 402 balance) or
                # an unimplemented backend fails the same way every time; retrying only waits.
                status = getattr(find_provider_status_error(exc), "status_code", None)
                if isinstance(exc, NotImplementedError) or (
                    isinstance(status, int) and 400 <= status < 500 and status not in _RETRYABLE_4XX
                ):
                    logger.error(
                        "LLM %s failed with a non-recoverable error; not retrying: %s",
                        operation,
                        describe_provider_error(exc),
                    )
                    if raise_call_failures:
                        raise
                    return None
                last_error = exc
                if attempt < max_retries:
                    delay = min(retry_base_delay_s * (2 ** attempt), 60.0)
                    logger.warning(
                        "LLM %s attempt %d/%d failed, retrying in %.0fs: %s",
                        operation,
                        attempt + 1,
                        max_retries + 1,
                        delay,
                        describe_provider_error(exc),
                    )
                    await sleep(delay)

        logger.error(
            "LLM %s failed after %d attempts: %s",
            operation,
            max_retries + 1,
            describe_provider_error(last_error),
        )
        if raise_call_failures and last_error is not None:
            raise last_error
        return None

    async def compress_content(self, content: str) -> str | None:
        """Ask the local LLM to summarize memory content for compression.

        Retries up to _COMPRESS_MAX_RETRIES times with a delay between attempts
        to handle transient LLM crashes. Returns the summary string, or None if
        all attempts fail.
        """
        system_prompt, user_prompt = build_compression_prompt(content)
        return await self._chat_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            operation="compression",
        )

    async def merge_content(self, existing_content: str, new_context: str) -> str | None:
        """Ask the local LLM to merge new context into a compressed memory."""
        if not existing_content.strip() or not new_context.strip():
            return None

        system_prompt, user_prompt = build_rehydration_prompt(existing_content, new_context)
        return await self._chat_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            operation="rehydration",
        )

    async def confirm_contradiction(
        self,
        *,
        name_a: str,
        content_a: str,
        name_b: str,
        content_b: str,
    ) -> bool | None:
        """Ask the LLM whether two nodes genuinely contradict each other.

        Returns True if contradiction confirmed, False if cleared as a false
        positive, or None if the LLM call failed and the group should be left
        in pending_llm_review for retry.
        """
        system_prompt, user_prompt = build_contradiction_prompt(
            name_a=name_a,
            content_a=content_a,
            name_b=name_b,
            content_b=content_b,
            wants_no_think=self._wants_no_think(),
        )
        raw = await self._chat_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            operation="contradiction_check",
            max_tokens=_VERDICT_MAX_TOKENS,
            temperature=0.0,
            max_retries=0,  # fail fast — don't block MCP on a down server
        )
        if raw is None:
            return None
        token = _leading_verdict(raw)
        if token == "CONFLICT":
            return True
        if token == "CLEAR":
            return False
        logger.warning("Unexpected contradiction check response: %r — treating as no confirmation", raw)
        return None

    async def confirm_same_entity(
        self,
        *,
        name_a: str,
        content_a: str,
        name_b: str,
        content_b: str,
    ) -> bool | None:
        """Ask the LLM whether two nodes refer to the same real-world entity.

        Used by the judge-gated merge pipeline (Part 2) to confirm identity before
        merging. Returns True if same entity confirmed, False if different entities,
        or None if the LLM call failed and the merge should be blocked (fail-safe).

        The prompt shows both nodes' names and content summaries, asks the neutral
        question without presupposing sameness, and expects a single-word response.
        """
        system_prompt, user_prompt = build_identity_judgment_prompt(
            name_a=name_a,
            content_a=content_a,
            name_b=name_b,
            content_b=content_b,
            wants_no_think=self._wants_no_think(),
        )
        raw = await self._chat_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            operation="identity_judgment",
            max_tokens=_VERDICT_MAX_TOKENS,
            temperature=0.0,
            max_retries=0,  # fail fast — don't block MCP on a down server
        )
        if raw is None:
            return None
        token = _leading_verdict(raw)
        if token == "SAME":
            return True
        if token == "DIFFERENT":
            return False
        logger.warning("Unexpected identity judgment response: %r — treating as no confirmation", raw)
        return None

    async def rederive_from_sources(
        self,
        *,
        kind: str,
        name: str,
        current_text: str,
        sources: list[str],
        source_times: list[str | None] | None = None,
    ) -> tuple[str, str | None] | None:
        """Rewrite a graph item's text from its REMAINING source episodes only (erasure repair).

        ``current_text`` is deliberately NOT sent to the model: it was derived partly from the
        deleted sources, so echoing it would let erased content survive the rewrite.

        ``kind`` is ``'fact'`` or ``'entity'``. Returns ``("supported", rewrite)`` when the sources
        support the item, ``("unsupported", None)`` when they do not, or ``None`` when the model
        gave no usable answer. A failed provider call raises its exception, so the caller can tell
        an outage (no attempt spent) from an item fault (#874). ``source_times``, when given, is
        aligned with ``sources`` (each source episode's stored time, or None) and rendered in the
        prompt per source.
        """
        system_prompt, user_prompt = build_derived_rederive_prompt(
            kind=kind,
            name=name,
            sources=sources,
            source_times=source_times,
            wants_no_think=self._wants_no_think(),
        )
        raw = await self._chat_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            operation="derived_rederive",
            max_tokens=_VERDICT_MAX_TOKENS,
            temperature=0.0,
            max_retries=0,
            raise_call_failures=True,
        )
        if raw is None:
            return None
        token = _leading_verdict(raw)
        if token == "UNSUPPORTED":
            return ("unsupported", None)
        if token == "SUPPORTED":
            match = re.match(r"\s*SUPPORTED\s*[:\-]\s*(.+)$", raw, re.IGNORECASE | re.DOTALL)
            text = match.group(1).strip() if match else ""
            if text:
                return ("supported", text)
        logger.warning("Unparseable derived_rederive response (kind=%s)", kind)
        return None

    async def repair_edge_facts(
        self,
        episode_content: str,
        edges: list[dict[str, str]],
    ) -> list[str | None]:
        """Use LLM to generate proper facts for edges with synthetic facts.

        Returns a list parallel to *edges* — each entry is the repaired fact
        string or None if the LLM failed to produce one.
        """
        if not edges:
            return []

        system_prompt, user_prompt = build_edge_fact_repair_prompt(
            episode_content=episode_content,
            edges=edges,
        )
        raw = await self._chat_text(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            operation="edge_fact_repair",
            max_tokens=512,
            temperature=0.2,
        )

        if not raw:
            return [None] * len(edges)

        # Parse numbered facts from LLM response.
        # _strip_thinking_tags may collapse newlines into spaces, so we split
        # on the numbered pattern rather than relying on line breaks.
        results: list[str | None] = [None] * len(edges)
        for match in re.finditer(r"(\d+)[.:\-)\s]+(.+?)(?=\s*\d+[.:\-)]|$)", raw.strip()):
            one_based_idx = int(match.group(1))
            idx = one_based_idx - 1
            fact = match.group(2).strip()
            if not fact:
                continue
            if 0 <= idx < len(edges):
                results[idx] = fact
            else:
                logger.warning(
                    "LLM edge fact repair returned out-of-range index=%d edge_count=%d; ignoring fact",
                    one_based_idx,
                    len(edges),
                )
        return results
