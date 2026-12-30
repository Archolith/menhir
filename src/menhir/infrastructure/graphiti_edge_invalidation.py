"""Menhir policy on the fork's ``EdgeInvalidationHook`` seam (#168 P1).

Safety property: information whose source is not human-approved (``GATE_APPROVED_HUMAN_SOURCES``)
never ends a stored edge whose first-writer source is human-approved. The authority is the
CAUSE edge's source, not the episode's: a stored human fact may supersede another human fact
even when an agent episode is what triggers the re-check. Every other pair keeps upstream
behaviour (INVALIDATE).

Durable facts the decision rests on:
* cause source: the cause edge's stored ``r.source`` when the graph has it; otherwise the cause
  was extracted by this call and carries this ``add_episode`` call's ``source_description``,
  bound per call in ``GraphitiClient.add_episode`` (``invalidation_guard_state``). Tasks copy
  the context when created, so concurrent calls cannot see each other's state.
* target source: ``r.source`` read from Neo4j by edge uuid, never the in-memory copy (a resolved
  duplicate has its attributes recomputed). ``GUARD_PRESERVED_EDGE_ATTRIBUTES`` keeps that stored
  value through the duplicate's full-replace save, so a paraphrase cannot reset the first writer.
* an edge with no stored source (new in this call, or not stamped yet) is not human-protected.

Any error answers KEEP (fail closed): a stored human edge is never ended on a failed lookup.

Statement order (2a, ``statement_order``; always on since the #168 freeze, kept as a seam): after the
authority check, on NEWER_CANDIDATE and CONTRADICTION, a cause said before its target answers KEEP,
so an older statement whose event date is later never ends a newer one; both stay live. It only
adds KEEP answers. "Said" is the episode time, read per edge (see ``_cause_said_earlier``). Each
such pair is recorded as an ``EdgeInvalidationConflict`` with ``kept_by = 'statement_order'``.

Known gap (fork): the OWN_END branch expires an edge whose own window is inverted or empty
without asking this hook.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, uuid5

from menhir.domain.namespace import (
    stamped_namespace,
    tenant_scope_cypher,
    tenant_scope_params,
)
from menhir.domain.self_identity import GATE_APPROVED_HUMAN_SOURCES
from menhir.infrastructure.graphiti_candidate_capture import report_read
from menhir.infrastructure.graphiti_client_core import REQUIRED_GRAPHITI_FORK

if TYPE_CHECKING:
    from graphiti_core.edges import EntityEdge

logger = logging.getLogger(__name__)

_SOURCE_LOOKUP_TIMEOUT_S = 10.0
_RECORD_TIMEOUT_S = 10.0

_STORED_EDGE_SOURCE_CYPHER = (
    f"MATCH ()-[r:RELATES_TO {{uuid: $uuid}}]->() WHERE {tenant_scope_cypher('r')} "
    "RETURN r.source AS source LIMIT 1"
)
_STORED_EDGE_SAID_CYPHER = (
    f"MATCH ()-[r:RELATES_TO {{uuid: $uuid}}]->() WHERE {tenant_scope_cypher('r')} "
    "RETURN r.reference_time AS said LIMIT 1"
)
#: Reasons the statement-order veto (2a) answers; OWN_END keeps today's answer.
_STATEMENT_ORDER_REASONS = frozenset({"newer_candidate", "contradiction"})

#: Standalone record per (kept edge, cause edge). Not an :Entity, so recall, merge eligibility
#: and the entity conflict groups are untouched. A repeat sighting never reopens a record an
#: operator has resolved; it only bumps ``last_seen_at``/``seen_count``.
KEPT_CONFLICT_CYPHER = """
UNWIND $rows AS row
// Keyed on the natural key, not the derived uuid: a record written under the older uuid
// derivation (no group id in it) is the same record and must be found, not duplicated.
MERGE (c:EdgeInvalidationConflict {
    kept_edge_uuid: row.kept_edge_uuid, cause_edge_uuid: row.cause_edge_uuid,
    group_id: row.group_id})
ON CREATE SET c.uuid = row.uuid, c.namespace = row.namespace, c.reason = row.reason,
    c.cause_source = row.cause_source,
    c.kept_fact = row.kept_fact, c.cause_fact = row.cause_fact, c.kept_by = row.kept_by,
    c.status = 'unresolved', c.created_at = datetime()
SET c.last_seen_at = datetime(), c.seen_count = coalesce(c.seen_count, 0) + 1,
    // #895: every endpoint entity of both facts, so erasing one finds the record even when
    // the cause edge was never stored (the edge-uuid lookup cannot find that).
    c.endpoint_uuids = coalesce(c.endpoint_uuids, [])
        + [u IN coalesce(row.endpoint_uuids, []) WHERE NOT u IN coalesce(c.endpoint_uuids, [])],
    // CF-331: every episode that caused a sighting, so erasing any of them finds the record.
    c.cause_episode_uuids = CASE
        WHEN row.cause_episode_uuid IS NULL
          OR row.cause_episode_uuid IN coalesce(c.cause_episode_uuids, [])
        THEN coalesce(c.cause_episode_uuids, [])
        ELSE coalesce(c.cause_episode_uuids, []) + [row.cause_episode_uuid]
    END
RETURN count(c) AS recorded
"""


KEPT_CONFLICT_CYPHER_NATIVE = KEPT_CONFLICT_CYPHER.replace("datetime()", "$now")


def is_human_source(source: object) -> bool:
    return str(source or "").strip().lower() in GATE_APPROVED_HUMAN_SOURCES


@dataclass(frozen=True)
class KeptEdge:
    """An edge the hook kept against a cause.

    ``kept_by``: ``authority`` (#377, a stored human edge against a non-human contradiction) or
    ``statement_order`` (2a, a cause said before the edge). A record without ``kept_by`` is an
    authority keep, as are records written before 2a.
    """

    reason: str
    kept_edge_uuid: str
    kept_group_id: str
    kept_fact: str
    cause_edge_uuid: str
    cause_fact: str
    cause_source: str
    kept_by: str = "authority"
    #: Endpoint entity uuids of both facts (#895), so an Entity erase finds the record.
    endpoint_uuids: tuple[str, ...] = ()


@dataclass(frozen=True)
class AllowedEnding:
    """An ending the hook allowed, copied at the ask before any mutation."""

    reason: str
    target_edge_uuid: str
    cause_edge_uuid: str
    cause_source_uuid: str
    cause_target_uuid: str
    target_was_expired: bool
    target_invalid_at_before: datetime | None


@dataclass
class InvalidationGuardState:
    """Per-call state for one ``GraphitiClient.add_episode`` invocation."""

    owner: str
    source: str
    kept: list[KeptEdge] = field(default_factory=list)
    stored_sources: dict[tuple[str, str], tuple[bool, str | None]] = field(default_factory=dict)
    stored_said: dict[tuple[str, str], datetime | None] = field(default_factory=dict)
    allowed: list[AllowedEnding] = field(default_factory=list)


invalidation_guard_state: ContextVar[InvalidationGuardState | None] = ContextVar(
    "menhir_invalidation_guard_state", default=None
)


class MenhirEdgeInvalidationHook:
    """Menhir adapter on the fork's ``EdgeInvalidationHook`` seam."""

    def __init__(self, driver: Any, *, statement_order: bool = False) -> None:
        self._driver = driver
        self._statement_order = statement_order

    async def decide_edge_invalidation(self, context: Any) -> Any:
        from graphiti_core.edge_invalidation import EdgeInvalidationDecision

        try:
            state = invalidation_guard_state.get()
            if await self._authority_keeps(state, context):
                return EdgeInvalidationDecision.KEEP
            if self._statement_order and await self._cause_said_earlier(state, context):
                return EdgeInvalidationDecision.KEEP
            if state is not None:
                try:
                    state.allowed.append(_allowed_ending(context))
                except Exception:
                    logger.debug("Could not record allowed ending", exc_info=True)
            return EdgeInvalidationDecision.INVALIDATE
        except Exception:
            logger.exception("Edge-invalidation hook failed; keeping the edge (fail closed)")
            self._record_fail_closed(invalidation_guard_state.get(), context)
            return EdgeInvalidationDecision.KEEP

    @staticmethod
    def _record_fail_closed(state: InvalidationGuardState | None, context: object) -> None:
        """A failed decision still leaves a conflict row: the edge was kept without an answer."""
        if state is None:
            return
        try:
            state.kept.append(_kept_edge(context, _reason(context), None, "error"))
        except Exception:
            logger.exception("Could not record the fail-closed keep")

    async def _authority_keeps(self, state: InvalidationGuardState | None, context: Any) -> bool:
        """#377: a non-human cause never ends a stored human edge."""
        if context.target_is_new:
            # Created by this very call, so it carries this call's source.
            return False
        cause_source = await self._cause_source(state, context.cause_edge)
        if is_human_source(cause_source):
            return False
        target_source = (await self._stored_source(state, context.target_edge))[1]
        if not is_human_source(target_source):
            return False
        reason = _reason(context)
        logger.info(
            "Edge-invalidation guard kept human edge=%s reason=%s cause_source=%s",
            context.target_edge.uuid, reason, cause_source,
        )
        if state is not None and reason == "contradiction":
            state.kept.append(_kept_edge(context, reason, cause_source, "authority"))
        return True

    async def _cause_said_earlier(
        self, state: InvalidationGuardState | None, context: Any
    ) -> bool:
        """2a: a statement said before the target's never ends it (veto only).

        "Said" is the episode time: this call's episode for its own mention (the target when
        ``target_is_new``, the cause on CONTRADICTION), the stored ``r.reference_time`` for any
        other edge. A missing or unparseable time keeps today's answer.
        """
        reason = _reason(context)
        if reason not in _STATEMENT_ORDER_REASONS:
            return False
        episode_said = _as_utc(getattr(getattr(context, "episode", None), "valid_at", None))
        if context.target_is_new:
            target_said = episode_said
        else:
            target_said = await self._stored_said(state, context.target_edge)
        if target_said is None:
            return False
        if reason == "contradiction":
            # The fork's CONTRADICTION cause is always this call's extracted mention.
            cause_said = episode_said
        else:
            cause_said = await self._stored_said(state, context.cause_edge)
        if cause_said is None or cause_said >= target_said:
            return False
        logger.info(
            "Edge-invalidation statement order kept edge=%s reason=%s target_said=%s "
            "cause=%s cause_said=%s",
            context.target_edge.uuid, reason, target_said.isoformat(),
            context.cause_edge.uuid, cause_said.isoformat(),
        )
        if state is not None:
            # Both reasons are recorded: the inversion this veto exists for is NEWER_CANDIDATE.
            cause_source = await self._cause_source(state, context.cause_edge)
            state.kept.append(_kept_edge(context, reason, cause_source, "statement_order"))
        return True

    async def _stored_said(
        self, state: InvalidationGuardState | None, edge: Any
    ) -> datetime | None:
        edge_uuid = str(edge.uuid)
        group_id = str(getattr(edge, "group_id", "") or "")
        key = (group_id, edge_uuid)
        if state is not None and key in state.stored_said:
            return state.stored_said[key]
        # A str group id never yields None params, so the tenancy fragment always filters.
        records = await self._lookup(
            _STORED_EDGE_SAID_CYPHER, uuid=edge_uuid, **tenant_scope_params(group_id)
        )
        said = _as_utc(records[0]["said"]) if records else None
        report_read("stored_edge_said", f"{group_id}:{edge_uuid}", [said])
        if state is not None:
            state.stored_said[key] = said
        return said

    async def _lookup(self, cypher: str, **params: Any) -> Any:
        """One stored-edge read (Neo4j only, no OpenAI), bounded by the lookup timeout."""
        result = await asyncio.wait_for(
            self._driver.execute_query(cypher, **params), timeout=_SOURCE_LOOKUP_TIMEOUT_S
        )
        return _records(result)

    async def _cause_source(self, state: InvalidationGuardState | None, cause: Any) -> str | None:
        """Stored source of a cause edge already in the graph, else this call's source.

        A cause the graph does not know yet is an edge extracted by this call.
        """
        found, stored = await self._stored_source(state, cause)
        if found:
            # An unstamped stored cause is not this call's text; it never inherits human state.
            return stored
        return state.source if state is not None else None

    async def _stored_source(
        self, state: InvalidationGuardState | None, edge: EntityEdge
    ) -> tuple[bool, str | None]:
        """``(found, r.source)`` of ``edge`` in its own namespace; found=False when not stored."""
        edge_uuid = str(edge.uuid)
        group_id = str(getattr(edge, "group_id", "") or "")
        key = (group_id, edge_uuid)
        if state is not None and key in state.stored_sources:
            return state.stored_sources[key]
        records = await self._lookup(
            _STORED_EDGE_SOURCE_CYPHER, uuid=edge_uuid, **tenant_scope_params(group_id)
        )
        value = records[0]["source"] if records else None
        source = str(value) if value else None
        report_read("stored_edge_source", f"{group_id}:{edge_uuid}", [source])
        answer = (bool(records), source)
        if state is not None:
            state.stored_sources[key] = answer
        return answer


def _endpoint_uuids(*edges: object) -> tuple[str, ...]:
    """The distinct non-empty endpoint entity uuids of ``edges``, in first-seen order."""
    found: list[str] = []
    for edge in edges:
        for value in (
            getattr(edge, "source_node_uuid", None),
            getattr(edge, "target_node_uuid", None),
        ):
            if value is None:
                continue
            text = str(value)
            if text and text not in found:
                found.append(text)
    return tuple(found)


def _kept_edge(context: Any, reason: str, cause_source: str | None, kept_by: str) -> KeptEdge:
    target, cause = context.target_edge, context.cause_edge
    return KeptEdge(
        reason=reason,
        kept_edge_uuid=str(target.uuid),
        kept_group_id=str(getattr(target, "group_id", "") or ""),
        kept_fact=str(getattr(target, "fact", "") or ""),
        cause_edge_uuid=str(cause.uuid),
        cause_fact=str(getattr(cause, "fact", "") or ""),
        cause_source=str(cause_source or ""),
        kept_by=kept_by,
        endpoint_uuids=_endpoint_uuids(target, cause),
    )


def _allowed_ending(context: object) -> AllowedEnding:
    target = getattr(context, "target_edge", None)
    cause = getattr(context, "cause_edge", None)
    return AllowedEnding(
        reason=_reason(context),
        target_edge_uuid=str(getattr(target, "uuid", "") or ""),
        cause_edge_uuid=str(getattr(cause, "uuid", "") or ""),
        cause_source_uuid=str(getattr(cause, "source_node_uuid", "") or ""),
        cause_target_uuid=str(getattr(cause, "target_node_uuid", "") or ""),
        target_was_expired=getattr(target, "expired_at", None) is not None,
        target_invalid_at_before=_as_utc(getattr(target, "invalid_at", None)),
    )


def _reason(context: Any) -> str:
    return str(getattr(context.reason, "value", context.reason))


def _records(result: Any) -> Any:
    records = getattr(result, "records", None)
    if records is None and isinstance(result, (tuple, list)):
        records = result[0] if result and isinstance(result[0], (tuple, list)) else result
    return records or []


def _as_utc(value: object) -> datetime | None:
    """A timezone-aware time, or None when missing or unparseable (naive is read as UTC)."""
    try:
        if value is None:
            return None
        to_native = getattr(value, "to_native", None)
        if callable(to_native):
            value = to_native()
        if isinstance(value, str):
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if not isinstance(value, datetime):
            return None
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, AttributeError):
        return None


def kept_conflict_rows(
    kept: list[KeptEdge], cause_episode_uuid: str | None = None
) -> list[dict[str, Any]]:
    """One row per distinct (kept edge, cause edge); the uuid is derived, so writes are idempotent."""
    rows: dict[str, dict[str, Any]] = {}
    for item in kept:
        scope = f"{item.kept_group_id}:" if item.kept_group_id else ""
        uid = str(
            uuid5(
                NAMESPACE_URL,
                f"menhir:edge-conflict:{scope}{item.kept_edge_uuid}:{item.cause_edge_uuid}",
            )
        )
        endpoints = list(dict.fromkeys(u for u in (item.endpoint_uuids or ()) if u))
        row = {
            "uuid": uid,
            "kept_edge_uuid": item.kept_edge_uuid,
            "cause_edge_uuid": item.cause_edge_uuid,
            "group_id": item.kept_group_id,
            "namespace": stamped_namespace(item.kept_group_id or None),
            "reason": item.reason,
            "cause_source": item.cause_source,
            "kept_fact": item.kept_fact,
            "cause_fact": item.cause_fact,
            "endpoint_uuids": endpoints,
        }
        if cause_episode_uuid:
            row["cause_episode_uuid"] = cause_episode_uuid
        if item.kept_by != "authority":
            # Absent means authority, so pre-2a records and rows read the same way.
            row["kept_by"] = item.kept_by
        existing = rows.setdefault(uid, row)
        if existing is not row:
            # A repeat sighting of the same pair unions the endpoints it saw (#895).
            for endpoint in endpoints:
                if endpoint not in existing["endpoint_uuids"]:
                    existing["endpoint_uuids"].append(endpoint)
    return list(rows.values())


def _is_falkor_driver(driver: Any) -> bool:
    from graphiti_core.driver.driver import GraphProvider

    return (
        getattr(driver, "_menhir_falkor_repo", None) is not None
        or getattr(driver, "provider", None) == GraphProvider.FALKORDB
    )


def kept_conflict_statement(
    kept: list[KeptEdge],
    cause_episode_uuid: str | None = None,
    *,
    native: bool = False,
) -> tuple[str, dict[str, Any]] | None:
    """``(cypher, params)`` recording ``kept``, or None when there is nothing to record."""
    rows = kept_conflict_rows(kept, cause_episode_uuid)
    if not rows:
        return None
    if native:
        from menhir.infrastructure.falkor import encode_instant

        return KEPT_CONFLICT_CYPHER_NATIVE, {
            "rows": rows,
            "now": encode_instant(datetime.now(timezone.utc)),
        }
    return KEPT_CONFLICT_CYPHER, {"rows": rows}


async def record_kept_conflicts_in_tx(
    run: Any,
    kept: list[KeptEdge],
    cause_episode_uuid: str | None = None,
    *,
    native: bool = False,
) -> int:
    """Same write inside an open publish transaction; ``run`` is ``async (cypher, params) -> rows``.

    A Cypher error propagates (it poisons the transaction), rolling the publish back.
    """
    statement = kept_conflict_statement(kept, cause_episode_uuid, native=native)
    if statement is None:
        return 0
    cypher, params = statement
    await asyncio.wait_for(run(cypher, params), timeout=_RECORD_TIMEOUT_S)
    return len(params["rows"])


async def record_kept_conflicts(
    driver: Any, kept: list[KeptEdge], cause_episode_uuid: str | None = None
) -> int:
    """Write unresolved conflict records for ``kept``; returns the number of rows sent."""
    statement = kept_conflict_statement(
        kept, cause_episode_uuid, native=_is_falkor_driver(driver)
    )
    if statement is None:
        return 0
    cypher, params = statement
    await asyncio.wait_for(driver.execute_query(cypher, **params), timeout=_RECORD_TIMEOUT_S)
    return len(params["rows"])


#: Edge properties the guard reads that must survive duplicate resolution. A paraphrased
#: restatement clears a stored edge's attributes and the save is a full replace, so without this
#: ``r.source`` is dropped and re-stamped with the restating call's source (first writer lost).
GUARD_PRESERVED_EDGE_ATTRIBUTES = ("source",)


def guarded_preserved_edge_attributes_kwargs(base: dict[str, Any]) -> dict[str, Any]:
    """``base`` preserved-attributes kwargs plus the guard's names (always non-empty)."""
    names = tuple(base.get("preserved_edge_attributes", ()))
    extra = tuple(n for n in GUARD_PRESERVED_EDGE_ATTRIBUTES if n not in names)
    return {"preserved_edge_attributes": names + extra}


def invalidation_hook_kwargs(
    graphiti_cls: Any, driver: Any, *, statement_order: bool = True
) -> dict[str, Any]:
    """``Graphiti(...)`` kwargs for the invalidation guard; refuses a fork without the seam."""
    try:
        params = inspect.signature(graphiti_cls.__init__).parameters
    except (TypeError, ValueError):
        params = {}
    # A **kwargs signature is a test double; the installed fork's explicit parameter is pinned by
    # tests/test_edge_invalidation_guard.py::test_installed_graphiti_has_the_explicit_seam.
    accepts_kwargs = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    if "edge_invalidation_hook" not in params and not accepts_kwargs:
        raise RuntimeError(
            f"Menhir requires {REQUIRED_GRAPHITI_FORK} or later "
            "(Graphiti(edge_invalidation_hook=...)); the installed graphiti_core has no "
            "edge_invalidation_hook, so an agent episode could expire a user-stated edge. "
            "Reinstall Menhir's pinned dependencies."
        )
    return {
        "edge_invalidation_hook": MenhirEdgeInvalidationHook(
            driver, statement_order=statement_order
        )
    }
