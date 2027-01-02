"""Embed one source-memory episode and write its vector with a receipt (ADR 0011).

Shared by the scheduler repair, the backfill script and ``menhir ingest-apply``, so every
writer prepares the same input, binds the write to the content it read, and records the same
receipt.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from hashlib import sha256
from typing import Any, Literal

from menhir.domain.secret_scrub import embed_input_text
from menhir.infrastructure.episode_lifecycle import UNCHECKED
from menhir.infrastructure.openai_calls import acreate_embedding
from menhir.infrastructure.openai_rate_limit import await_with_backoff_aware_timeout
from menhir.infrastructure.send_guard import (
    SendRefused,
    bind_send_guard,
    ids_readable_guard,
)

#: written: the vector and receipt landed. refused: the write premise no longer held (content
#: changed, node erased or sealed, namespace erasing, or another writer replaced the vector).
#: empty: the embedder returned no usable vector.
Outcome = Literal["written", "refused", "empty"]


class EmbedFailed(Exception):
    """The embedder raised (or timed out). Write errors are not wrapped: they propagate as is."""

    def __init__(self, cause: BaseException) -> None:
        super().__init__(f"{cause.__class__.__name__}: {cause}")
        self.cause = cause


async def embed_and_write(
    graph: Any,
    row: dict[str, Any],
    *,
    embed: Callable[[str], Awaitable[list[float] | None]],
    model: str,
    since: Mapping[str, int],
    timeout_s: float | None = None,
    expected_embedding_at: Any = UNCHECKED,
) -> Outcome:
    """Embed ``row``'s stored content and write it, conditioned on that exact content.

    ``since`` is ``dict(namespace_erasure_epochs())`` from before ``row`` was listed: text an
    erase has covered since is not sent, and the outcome is ``refused``.
    Embedder errors raise ``EmbedFailed``, so each caller keeps its own failure policy.
    """
    uuid = str(row["uuid"])
    if uuid not in await asyncio.to_thread(graph.readable_ids, [uuid], since=since):
        return "refused"
    text = prepared_input(row)
    guard = ids_readable_guard(graph.readable_ids, [uuid], since=since)
    try:
        with bind_send_guard(guard):
            call = embed(text)
            embedding = (
                await await_with_backoff_aware_timeout(call, timeout_s=timeout_s)
                if timeout_s is not None
                else await call
            )
    except SendRefused:
        return "refused"
    except Exception as exc:
        raise EmbedFailed(exc) from exc
    return await write_embedding(
        graph, row, embedding, model=model, expected_embedding_at=expected_embedding_at
    )


def prepared_input(row: dict[str, Any]) -> str:
    """The text the embedder receives for ``row``: redacted like the ingest step, then cut."""
    return embed_input_text(str(row.get("content") or ""))


async def write_embedding(
    graph: Any,
    row: dict[str, Any],
    embedding: list[float] | None,
    *,
    model: str,
    expected_embedding_at: Any = UNCHECKED,
) -> Outcome:
    """Write a vector computed from ``prepared_input(row)``, conditioned on the content read."""
    if not embedding:
        return "empty"
    content = str(row.get("content") or "")
    text = embed_input_text(content)
    kwargs: dict[str, Any] = {
        "expected_content": content,
        "embedding_input_sha256": sha256(text.encode("utf-8")).hexdigest(),
    }
    if expected_embedding_at is not UNCHECKED:
        kwargs["expected_embedding_at"] = expected_embedding_at
    # Off the event loop: the write takes a namespace fence lock.
    ok = await asyncio.to_thread(
        graph.set_episode_content_embedding, str(row["uuid"]), embedding, model, **kwargs
    )
    return "written" if ok else "refused"


def resolve_openai_embedder(settings: Any) -> tuple[Any, str]:
    """Build the OpenAI-compatible embed client and model name recall uses."""
    from menhir.infrastructure.observability import build_async_openai_client
    from menhir.infrastructure.providers import ProviderConfig

    provider = ProviderConfig.for_graphiti_embedder(settings)
    if not provider.supports_graphiti_openai_contract():
        raise RuntimeError(
            f"Graphiti embed provider is not OpenAI-compatible: {provider.kind.value}"
        )
    # Stripped: the stamp must equal the selector's and recall's comparable_model() form.
    embed_model = (provider.embed_model or "").strip()
    if not embed_model:
        raise RuntimeError("Graphiti embed model is blank.")
    client = build_async_openai_client(
        base_url=provider.base_url,
        api_key=provider.api_key,
        settings=settings,
    )
    return client, embed_model


async def openai_embed_text(client: Any, *, model: str, text: str) -> list[float]:
    response = await acreate_embedding(
        client.embeddings.create, {"model": model, "input": [text]}, label="source_embed"
    )
    data = sorted(getattr(response, "data", []), key=lambda item: int(getattr(item, "index", 0)))
    return [float(v) for v in getattr(data[0], "embedding")]


async def openai_embed_texts(client: Any, *, model: str, texts: list[str]) -> list[list[float]]:
    """Embed several texts in one request; vectors come back in input order."""
    response = await acreate_embedding(
        client.embeddings.create, {"model": model, "input": list(texts)}, label="source_embed"
    )
    data = sorted(getattr(response, "data", []), key=lambda item: int(getattr(item, "index", 0)))
    if len(data) != len(texts):
        raise RuntimeError(f"embeddings response has {len(data)} vectors for {len(texts)} inputs")
    return [[float(v) for v in getattr(item, "embedding")] for item in data]


def fitted_batch_embedder(
    embed_texts: Callable[[list[str]], Awaitable[list[list[float]]]], dimension: int | None
) -> Callable[[list[str]], Awaitable[list[list[float] | None]]]:
    """``fitted_embedder`` for a batch: each vector gets the dimension cut."""
    from menhir.infrastructure.embedding_dimensions import fit_embedding_dimension

    async def embed(texts: list[str]) -> list[list[float] | None]:
        return [fit_embedding_dimension(v, dimension) for v in await embed_texts(texts)]

    return embed


def fitted_embedder(
    embed_text: Callable[[str], Awaitable[list[float]]], dimension: int | None
) -> Callable[[str], Awaitable[list[float] | None]]:
    """Wrap a raw embedder with the service's dimension cut; a short vector becomes None."""
    from menhir.infrastructure.embedding_dimensions import fit_embedding_dimension

    async def embed(text: str) -> list[float] | None:
        return fit_embedding_dimension(await embed_text(text), dimension)

    return embed
