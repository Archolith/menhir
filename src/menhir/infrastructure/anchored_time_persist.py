"""Persist the anchored-time contract on the RELATES_TO edges it was computed for (P2).

Graphiti's edge resolution clears hook-time edge attributes, so the contract is written by a
Menhir-owned step after ``add_episode`` returns. Every write is bound to the call that produced it:

- the report must have been created during this call (a reused receipt can carry an older one);
- an edge uuid must appear in this call's returned edges (a duplicate resolves to an existing
  edge with another uuid, so the extracted uuid is absent and nothing is written);
- the edge must list this call's episode and carry no contract yet (write-once; a replay is a
  no-op), and belong to this call's tenant.

Failure never fails ingest: missing properties mean exactly the pre-P2 behavior.

P3 (world-end expiry under MENHIR_ANCHORED_TIME_RESOLVER): Graphiti never expires a world-ended edge for its own end
(``MenhirEdgeExpiryHook`` answers ``WORLD_END``), so nothing is ever un-expired here. When a row
carries ``time_world_end``, the same locked write stamps ``time_expiry = 'world_end'`` on an
edge that is still live and whose ``invalid_at`` is still that end. The stamp is informational.

The contract string is ``at1|...`` unless the blind attach check ran for the episode, then ``at2|...``
with the attach prompt version and model appended.
"""
from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
import json
import logging
from typing import TYPE_CHECKING, Any

from menhir.domain.namespace import (
    DEFAULT_NAMESPACE,
    namespace_spellings,
    tenant_scope_cypher,
)
from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J, CypherDialect

if TYPE_CHECKING:
    from menhir.infrastructure.falkor_atomic import CommandOutcome
    from menhir.infrastructure.falkor_publish import PublishCapture

logger = logging.getLogger(__name__)

CONTRACT_SCHEMA = "at1"
CONTRACT_SCHEMA_ATTACH = "at2"
EXPRESSION_MAX_CHARS = 120
PERSIST_TIMEOUT_S = 5.0

#: Every property this step may set. Erasure needs no registry: they live on the edge.
CONTRACT_PROPERTIES = (
    "time_basis",
    "time_expression",
    "time_kind",
    "time_granularity",
    "time_window_start",
    "time_window_end",
    "time_anchor_ref",
    "time_anchor_offset",
    "time_planned_start",
    "time_planned_end",
    "time_outcome",
    "time_speech_date",
    "time_ambiguity",
    "time_contract",
)

#: Edge properties Graphiti must keep on a resolved duplicate (fork preserved_edge_attributes).
PRESERVED_EDGE_ATTRIBUTES = CONTRACT_PROPERTIES + ("time_expiry", "time_world_end")

_ELIGIBLE = (
    tenant_scope_cypher("r") + " "
    "AND r.group_id = $group_id "
    "AND r.time_contract IS NULL "
    "AND $episode_uuid IN coalesce(r.episodes, [])"
)

#: Read-committed reads do not lock, so two concurrent writers could both see
#: ``time_contract IS NULL``. The dummy SET/REMOVE takes the edge's write lock (held to commit)
#: and every condition is re-read under it; tests/test_anchored_time_persist_lock_live.py races it.
LOCK_PROPERTY = "_menhir_time_lock"

PERSIST_CYPHER = (
    "UNWIND $rows AS row "
    "MATCH ()-[r:RELATES_TO {uuid: row.uuid}]->() "
    "WHERE " + _ELIGIBLE + " "
    f"SET r.{LOCK_PROPERTY} = true "
    f"REMOVE r.{LOCK_PROPERTY} "
    "WITH r, row "
    "WHERE " + _ELIGIBLE + " "
    "SET " + ", ".join(f"r.{name} = row.{name}" for name in CONTRACT_PROPERTIES) + " "
    "RETURN count(r) AS written"
)

#: P3 (world-end expiry under MENHIR_ANCHORED_TIME_RESOLVER): same lock and re-check, then stamp the world end on a live
#: edge whose ``invalid_at`` is still the instant recorded at extraction. Never touches
#: ``expired_at``: a contradiction that expired or truncated the edge leaves it unstamped.
_EXPIRY_PERSIST_PREFIX = (
    "UNWIND $rows AS row "
    "MATCH ()-[r:RELATES_TO {uuid: row.uuid}]->() "
    "WHERE " + _ELIGIBLE + " "
    f"SET r.{LOCK_PROPERTY} = true "
    f"REMOVE r.{LOCK_PROPERTY} "
    "WITH r, row "
    "WHERE " + _ELIGIBLE + " "
    "SET " + ", ".join(f"r.{name} = row.{name}" for name in CONTRACT_PROPERTIES) + " "
    "WITH r, row, (row.time_world_end_s IS NOT NULL AND r.expired_at IS NULL "
    "AND r.invalid_at IS NOT NULL "
)
_EXPIRY_PERSIST_SUFFIX = (
    ") AS stamp "
    "FOREACH (_ IN CASE WHEN stamp THEN [1] ELSE [] END | "
    "SET r.time_expiry = 'world_end', r.time_world_end = row.time_world_end) "
    "RETURN count(r) AS written, sum(CASE WHEN stamp THEN 1 ELSE 0 END) AS stamped"
)
# Full precision: a contradiction that moved invalid_at by under 1 ms must still win.
_EXPIRY_COMPARISON_NEO4J = (
    "AND datetime(r.invalid_at).epochSeconds = row.time_world_end_s "
    "AND datetime(r.invalid_at).nanosecond = row.time_world_end_ns"
)
# FalkorDB stores every datetime as its UTC-normalised isoformat string, so the stored
# ``invalid_at`` and the row's ``time_world_end_utc`` compare equal exactly, microseconds included.
# FalkorDB has no ``datetime()`` function, so the comparison must be string equality.
_EXPIRY_COMPARISON_FALKOR = "AND r.invalid_at = row.time_world_end_utc"
EXPIRY_PERSIST_CYPHER = (
    _EXPIRY_PERSIST_PREFIX + _EXPIRY_COMPARISON_NEO4J + _EXPIRY_PERSIST_SUFFIX
)
EXPIRY_PERSIST_CYPHER_FALKOR = (
    _EXPIRY_PERSIST_PREFIX + _EXPIRY_COMPARISON_FALKOR + _EXPIRY_PERSIST_SUFFIX
)


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def contract_rows(report: Any, edge_uuids: Iterable[str], speech_date: date | None) -> list[dict]:
    """One parameter row per result whose edge is among ``edge_uuids``. Pure."""
    allowed = {str(u) for u in edge_uuids if u}
    contract = f"{CONTRACT_SCHEMA}|{report.prompt_version}|{report.model}"
    attach_model = getattr(report, "attach_model", "")
    if attach_model:
        contract = (f"{CONTRACT_SCHEMA_ATTACH}|{report.prompt_version}|{report.model}|"
                    f"{getattr(report, 'attach_prompt_version', '')}|{attach_model}")
    rows = []
    for result in report.results:
        if result.edge_uuid not in allowed:
            continue
        planned = result.planned_window or (None, None)
        expression = result.expression[:EXPRESSION_MAX_CHARS] if result.expression else None
        offset = (json.dumps(result.anchor_offset, sort_keys=True, separators=(",", ":"))
                  if result.anchor_offset else None)
        rows.append({
            "uuid": result.edge_uuid,
            "time_basis": result.basis,
            "time_expression": expression,
            "time_kind": result.kind,
            "time_granularity": result.granularity,
            "time_window_start": _iso(result.window_start),
            "time_window_end": _iso(result.window_end),
            "time_anchor_ref": result.anchor_ref,
            "time_anchor_offset": offset,
            "time_planned_start": _iso(planned[0]),
            "time_planned_end": _iso(planned[1]),
            "time_outcome": result.reason,
            "time_speech_date": _iso(speech_date),
            "time_ambiguity": getattr(result, "ambiguity", None),
            "time_contract": contract,
        })
        world_end = getattr(result, "world_end", None)
        if world_end is not None and getattr(report, "expiry", False):
            # Only P3 rows carry these keys, so a flag-off row is exactly the P2 row.
            rows[-1]["time_world_end"] = world_end.isoformat()
            rows[-1]["time_world_end_s"], rows[-1]["time_world_end_ns"] = _epoch_s_ns(world_end)
    return rows


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _epoch_s_ns(value: datetime) -> tuple[int, int]:
    """(floor epoch seconds, nanosecond of second), as Neo4j's epochSeconds/nanosecond; exact."""
    aware = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    seconds, rest = divmod(aware - _EPOCH, timedelta(seconds=1))
    return seconds, rest // timedelta(microseconds=1) * 1000


def _utc_isoformat(value: str) -> str:
    """UTC-normalised isoformat of a stored datetime string (naive means UTC, as in Graphiti)."""
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    else:
        stamp = stamp.astimezone(timezone.utc)
    return stamp.isoformat()


def _namespace_of(group_id: str) -> str:
    return group_id or DEFAULT_NAMESPACE


def persist_statement(
    report: Any,
    *,
    episode_uuid: str | None,
    group_id: str,
    edge_uuids: Iterable[str],
    speech_date: date | None,
    dialect: CypherDialect = NEO4J,
) -> tuple[str, dict[str, Any], bool] | None:
    """``(cypher, params, expiry)`` for this call's contract write, or None when there is nothing
    to write (``report.persist`` is then set to ``no_episode`` / ``no_rows``)."""
    if not episode_uuid:
        report.persist = "no_episode"
        return None
    rows = contract_rows(report, edge_uuids, speech_date)
    if not rows:
        report.persist = "no_rows"
        return None
    params = {
        "rows": rows,
        "group_id": group_id,
        "episode_uuid": episode_uuid,
        "tenant_namespaces": namespace_spellings(_namespace_of(group_id)),
    }
    expiry = any("time_world_end_s" in row for row in rows)
    if dialect.native and expiry:
        for row in rows:
            if "time_world_end" in row:
                row["time_world_end_utc"] = _utc_isoformat(row["time_world_end"])
    if not expiry:
        statement = PERSIST_CYPHER
    else:
        statement = EXPIRY_PERSIST_CYPHER_FALKOR if dialect.native else EXPIRY_PERSIST_CYPHER
    return statement, params, expiry


async def persist_anchored_time_in_tx(
    run: Any,
    report: Any,
    *,
    episode_uuid: str | None,
    group_id: str,
    edge_uuids: Iterable[str],
    speech_date: date | None,
) -> None:
    """Same write inside an open publish transaction.

    ``run`` is ``async (cypher, params) -> list[dict]`` bound to that transaction. Unlike
    ``persist_anchored_time`` it cannot swallow a Cypher error: a failed statement poisons the
    transaction, so the error propagates and the publish rolls back and is retried.
    """
    prepared = persist_statement(
        report,
        episode_uuid=episode_uuid,
        group_id=group_id,
        edge_uuids=edge_uuids,
        speech_date=speech_date,
    )
    if prepared is None:
        return
    statement, params, expiry = prepared
    records = await run(statement, params)
    report.persisted = int(records[0]["written"]) if records else 0
    if expiry and records:
        report.stamped = int(records[0]["stamped"] or 0)
    report.persist = "ok"


#: Per-row form of ``EXPIRY_PERSIST_CYPHER``'s ``stamped`` column, for a composed command.
STAMPED_ROW_EXPRESSION = "CASE WHEN stamp THEN 1 ELSE 0 END"


def persist_anchored_time_in_command(
    capture: PublishCapture,
    report: object,
    *,
    episode_uuid: str | None,
    group_id: str,
    edge_uuids: Iterable[str],
    speech_date: date | None,
) -> None:
    """Same write as a step of a fenced Falkor publish's one composed command.

    The written and stamped counts are result columns of that command, so ``report`` is filled in
    once it commits. A failure anywhere rolls the contract back with the rest of the publish.
    """
    prepared = persist_statement(
        report,
        episode_uuid=episode_uuid,
        group_id=group_id,
        edge_uuids=edge_uuids,
        speech_date=speech_date,
        dialect=FALKOR,
    )
    if prepared is None:
        return
    statement, params, expiry = prepared
    capture.plan.write(
        statement,
        params,
        label="anchored_time",
        outputs={"stamped": STAMPED_ROW_EXPRESSION} if expiry else None,
    )

    def committed(outcome: CommandOutcome | None) -> None:
        report.persist = "ok"  # type: ignore[attr-defined]
        if outcome is None:
            return  # settled after an interrupted dispatch: the counts were never read
        report.persisted = outcome.counts["anchored_time"]  # type: ignore[attr-defined]
        if expiry:
            report.stamped = outcome.outputs["anchored_time"]["stamped"]  # type: ignore[attr-defined]

    capture.on_commit(committed)


async def persist_anchored_time(
    driver: Any,
    report: Any,
    *,
    episode_uuid: str | None,
    group_id: str,
    edge_uuids: Iterable[str],
    speech_date: date | None,
) -> None:
    """Write the contract for this call's new edges. Sets ``report.persist``; never raises
    except on cancellation."""
    from graphiti_core.driver.driver import GraphProvider

    native = getattr(driver, "provider", None) == GraphProvider.FALKORDB
    prepared = persist_statement(
        report,
        episode_uuid=episode_uuid,
        group_id=group_id,
        edge_uuids=edge_uuids,
        speech_date=speech_date,
        dialect=FALKOR if native else NEO4J,
    )
    if prepared is None:
        return
    statement, params, expiry = prepared
    rows = params["rows"]
    try:
        # FalkorDriver builds the Cypher parameters from **kwargs, so params=... and routing_=...
        # would be bound as $params/$routing_ instead of the rows being passed top-level.
        kwargs = params if native else {"params": params, "routing_": "w"}
        result = await asyncio.wait_for(
            driver.execute_query(statement, **kwargs), timeout=PERSIST_TIMEOUT_S
        )
        records = ((result[0] if result is not None else []) if native
                   else (getattr(result, "records", None) or []))
        report.persisted = int(records[0]["written"]) if records else 0
        if expiry and records:
            report.stamped = int(records[0]["stamped"] or 0)
        report.persist = "ok"
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # never fail ingest over telemetry-grade metadata
        report.persist = "error"
        logger.warning(
            "Anchored-time contract not persisted episode=%s rows=%d error=%s",
            episode_uuid, len(rows), type(exc).__name__,
        )
