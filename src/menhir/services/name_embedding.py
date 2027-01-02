"""Best-effort embedding of an entity name, matching Graphiti's input text.

Shared by candidate approval and the operator entity-split surface. A failed or
hung embedder returns None; callers decide whether that is acceptable.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.infrastructure.openai_rate_limit import await_with_backoff_aware_timeout
from menhir.infrastructure.send_guard import SendRefused

logger = logging.getLogger(__name__)

#: A hung embedder must not hold an approval; past this the candidate is approved unembedded.
#: Kept well under the stdio bridge's 30 s HTTP timeout, with no 429-backoff extension, so the
#: embed alone cannot make a caller see a failure for an approval that committed.
EMBED_TIMEOUT_S = 10.0
_EMBED_TIMEOUT_S = EMBED_TIMEOUT_S

_Scrub = Callable[[object], object]
_Timeout = Callable[..., Awaitable[Any]]


async def embed_entity_name(
    graphiti_client: object,
    name: str,
    *,
    label: str,
    scrub: _Scrub | None = None,
    with_timeout: _Timeout | None = None,
    timeout_s: float | None = None,
) -> list[float] | None:
    """Embed an entity name the way Graphiti does, or return None.

    ``label`` is for the log line: a uuid, never the name. The optional hooks
    let callers keep their own module-level test seams.
    """
    scrub_fn = ensure_scrubbed if scrub is None else scrub
    timeout_fn = await_with_backoff_aware_timeout if with_timeout is None else with_timeout
    limit_s = _EMBED_TIMEOUT_S if timeout_s is None else timeout_s
    try:
        # Graphiti embeds an entity name with only newlines replaced; match it, after scrubbing,
        # because a candidate staged before labels were scrubbed can carry a secret in its name.
        text = str(scrub_fn(name) or "").replace("\n", " ")
        if not text.strip():
            return None
        embed = getattr(graphiti_client, "embed_query", None)
        if embed is None:
            return None
        vector = await timeout_fn(embed(text), timeout_s=limit_s, max_extension=0.0)
        result = [float(value) for value in vector] if vector is not None else []
    except SendRefused:
        raise
    except Exception as exc:  # noqa: BLE001 - best-effort: embed errors never fail a caller
        # The exception text can echo the embedded name; log only the uuid and error type.
        logger.warning("Name embedding failed for %s (%s)", label, type(exc).__name__)
        return None
    return result or None
