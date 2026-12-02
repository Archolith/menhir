"""Model prices for paid replay budgets (#469 version migration, decision M6).

USD per 1M tokens at the standard tier, static and dated per group: no live lookups. A migration
reserves at these rates, which bound the Flex tier (half price) from above. A model without a
row has no price; a run that would pay for it is refused rather than priced at zero.

Rows mirror the archolith-bench ``core/pricing.py`` table for the models Menhir ingests with.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

#: Bump when a rate changes, so a dry run's approval covers the table it priced with.
PRICE_TABLE_VERSION = "2026-12-01"


@dataclass(frozen=True)
class ModelRates:
    input: float
    cached_input: float
    output: float


RATES_PER_1M: dict[str, ModelRates] = {
    # OpenAI gpt-6-luna Standard, short context (<=272K input); openai.com/api/pricing, 2026-10-15
    "gpt-6-luna": ModelRates(0.10, 0.01, 0.50),
    # OpenAI (June 2026 published rates)
    "gpt-5.2": ModelRates(1.75, 0.175, 14.00),
    "gpt-5.1": ModelRates(1.25, 0.125, 10.00),
    "gpt-5": ModelRates(1.25, 0.125, 10.00),
    "gpt-5-mini": ModelRates(0.25, 0.025, 2.00),
    "gpt-5-nano": ModelRates(0.05, 0.005, 0.40),
    "gpt-4.1": ModelRates(2.00, 0.50, 8.00),
    "gpt-4.1-mini": ModelRates(0.40, 0.10, 1.60),
    "gpt-4.1-nano": ModelRates(0.10, 0.025, 0.40),
    "gpt-4o": ModelRates(2.50, 1.25, 10.00),
    "gpt-4o-mini": ModelRates(0.15, 0.075, 0.60),
    # Embeddings: no output tokens
    "text-embedding-3-small": ModelRates(0.02, 0.02, 0.0),
    "text-embedding-3-large": ModelRates(0.13, 0.13, 0.0),
}

_SNAPSHOT_SUFFIX = re.compile(r"-\d{4}-\d{2}-\d{2}$")

#: Characters per token used to bound a request's input tokens before it is sent. English and
#: JSON run about 4, CJK text near 1. A bound of 1 holds for every script, so a settled cost
#: never passes its reservation; input is the cheap side, so the over-reservation is small.
CHARS_PER_TOKEN_BOUND = 1


class UnknownModelPrice(LookupError):
    """No rate is recorded for this model."""


def strip_snapshot_suffix(model: str) -> str:
    """``gpt-4o-2024-08-06`` -> ``gpt-4o``; a name without a dated suffix is returned as is."""
    return _SNAPSHOT_SUFFIX.sub("", str(model or ""), count=1)


def rates_for(model: str) -> ModelRates:
    """Rates for ``model``; a dated snapshot suffix is stripped. Raises ``UnknownModelPrice``."""
    name = str(model or "")
    for key in (name, _SNAPSHOT_SUFFIX.sub("", name, count=1)):
        if key in RATES_PER_1M:
            return RATES_PER_1M[key]
    raise UnknownModelPrice(name)


def chat_reservation_usd(request: dict[str, Any], *, default_max_output: int = 16384) -> float:
    """An upper bound on what ``request`` can cost: its text at the input rate plus its output
    limit at the output rate."""
    rates = rates_for(request.get("model", ""))
    text = sum(
        len(repr(request.get(name, ""))) for name in ("messages", "response_format", "tools")
    )
    input_tokens = -(-text // CHARS_PER_TOKEN_BOUND)
    output = request.get("max_completion_tokens") or request.get("max_tokens") or default_max_output
    return (input_tokens * rates.input + int(output) * rates.output) / 1_000_000


def chat_cost_usd(model: str, usage: Any) -> float | None:
    """The cost of one response from its ``usage``; None when the usage is missing."""
    if usage is None:
        return None
    get = usage.get if isinstance(usage, dict) else (lambda k, d=None: getattr(usage, k, d))
    prompt = get("prompt_tokens") or 0
    completion = get("completion_tokens") or 0
    details = get("prompt_tokens_details") or {}
    cached = (details.get("cached_tokens") if isinstance(details, dict) else getattr(details, "cached_tokens", 0)) or 0
    rates = rates_for(model)
    cached = min(int(cached), int(prompt))
    uncached = int(prompt) - cached
    return (
        uncached * rates.input + cached * rates.cached_input + int(completion) * rates.output
    ) / 1_000_000


def embedding_cost_usd(model: str, texts: list[str]) -> float:
    """An upper bound for embedding ``texts`` (characters / ``CHARS_PER_TOKEN_BOUND``)."""
    chars = sum(len(t) for t in texts)
    return -(-chars // CHARS_PER_TOKEN_BOUND) * rates_for(model).input / 1_000_000
