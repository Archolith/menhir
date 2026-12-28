"""Per-search step records, so two databases can be compared search by search.

Off by default: a process-wide sink is installed by whatever wants the records, and nothing is
recorded while none is. There is no setting, environment variable, file or endpoint behind it.

A record holds hashes of the query and of the ranked text, never the text itself, so a record can
be kept or logged without keeping what a caller searched for or what the graph remembered. A
fault in a sink, or in hashing, is logged by exception type only and never reaches the search.
A step that fails keeps only its lane, its backend, how long it ran and its exception's class
name: never the query, the ids, the hashes or the message.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from graphiti_core.search.search_filters import SearchFilters

logger = logging.getLogger(__name__)

#: One returned item: its uuid, the sha256 of its ranked text and its rank score.
StepResult = tuple[str, str, float | None]


@dataclass(frozen=True)
class SearchStepRecord:
    """What one search step did: its scope, its counts and its returned items, by hash."""

    failed: ClassVar[bool] = False

    lane: str
    query_sha256: str | None
    group_ids: tuple[str, ...] | None
    limit: int
    filter_sha256: str | None
    total: int | None
    candidates: int | None
    results: tuple[StepResult, ...]
    database_ms: float | None
    ranking_ms: float | None


@dataclass(frozen=True)
class SearchStepFailure:
    """What a step that raised returned nothing for: its lane, backend, duration and error type."""

    failed: ClassVar[bool] = True

    lane: str
    backend: str | None
    elapsed_ms: float
    error_type: str


#: What a sink receives: a step's record, or the failure of the step named by its lane.
SearchStep = SearchStepRecord | SearchStepFailure

_sink: Callable[[SearchStep], None] | None = None


def set_search_step_sink(sink: Callable[[SearchStep], None] | None) -> None:
    """Install the process-wide sink, or ``None`` to record nothing."""
    global _sink
    _sink = sink


def search_step_sink() -> Callable[[SearchStep], None] | None:
    """The installed sink, or ``None`` when no search records are wanted."""
    return _sink


def text_sha256(text: str) -> str:
    """The sha256 of a string; a lone surrogate hashes rather than raising."""
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def ranked_text_sha256(*fields: object) -> str:
    """The sha256 of the ranked fields in order; a field that is not a string reads as ''."""
    values = [field if isinstance(field, str) else "" for field in fields]
    return text_sha256(json.dumps(values))


def filter_sha256(search_filter: SearchFilters | None) -> str | None:
    """The sha256 of the filter's JSON, or ``None`` when there is no filter."""
    if search_filter is None:
        return None
    return text_sha256(search_filter.model_dump_json())


def emit_search_step(sink: Callable[[SearchStep], None], build: Callable[[], SearchStep]) -> None:
    """Build one record or failure and hand it to the sink; a fault here never breaks a search."""
    try:
        sink(build())
    except Exception as exc:
        logger.warning("Search step record dropped: %s", type(exc).__name__)


def _backend(driver: object) -> str | None:
    """The driver's provider value in lower case, or ``None``; never raises."""
    try:
        provider = getattr(driver, "provider", None)
        value = getattr(provider, "value", None)
    except Exception:
        return None
    return None if value is None else str(value).lower()


@asynccontextmanager
async def record_search_failure(lane: str, driver: object) -> AsyncIterator[None]:
    """Record a failure of the step named ``lane``, then re-raise the body's exception as it is.

    Without a sink nothing is timed and nothing is emitted.
    """
    sink = search_step_sink()
    if sink is None:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    except BaseException as exc:
        failure = SearchStepFailure(
            lane=lane,
            backend=_backend(driver),
            elapsed_ms=(time.perf_counter() - started) * 1000.0,
            error_type=type(exc).__name__,
        )
        emit_search_step(sink, lambda: failure)
        raise
