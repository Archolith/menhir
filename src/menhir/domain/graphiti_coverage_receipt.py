"""Production Graphiti-stage coverage receipt on queue :Episodic nodes (#469, ADR 0011 section 4).

The receipt counts only while it is bound to the node's current ``processing_state`` and
``processing_completed_at``; any later transition or receipt-less writer moves those, so a stale
receipt reads as unknown, never as a wrong outcome.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

GRAPHITI_COVERAGE_RECEIPT_SCHEMA_VERSION = 1

COVERAGE_PREFIX = "ingest_graphiti_cov_"

CoverageOutcome = Literal["complete", "no_output", "failed"]
BoundState = Literal["READY", "FAILED"]

_OUTCOMES: frozenset[str] = frozenset({"complete", "no_output", "failed"})
_BOUND_STATES: frozenset[str] = frozenset({"READY", "FAILED"})

_PARAM_FIELDS: tuple[str, ...] = (
    "schema_version",
    "stage_version",
    "outcome",
    "reason",
    "menhir_build",
    "graphiti_build",
    "settings_sha256",
    "chat_model",
)

COVERAGE_FIELDS = (*_PARAM_FIELDS, "bound_state", "bound_at")

_NODE_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: Reasons are identifiers such as an exception class name, never free text: free text can carry
#: user content.
_REASON_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,120}$")


@dataclass(frozen=True)
class GraphitiCoverageReceipt:
    """A production Graphiti-stage coverage receipt, safe to store as node properties."""

    stage_version: str
    outcome: CoverageOutcome
    reason: str | None
    menhir_build: str
    graphiti_build: str
    settings_sha256: str | None = None
    chat_model: str | None = None

    def __post_init__(self) -> None:
        if self.outcome not in _OUTCOMES:
            raise ValueError(f"unknown coverage outcome {self.outcome!r}")
        for name in ("stage_version", "menhir_build", "graphiti_build"):
            value = getattr(self, name)
            if not value or value != value.strip():
                raise ValueError(f"{name} must be non-empty without leading or trailing whitespace")
        if self.reason is not None and _REASON_PATTERN.fullmatch(self.reason) is None:
            raise ValueError("reason must be a short identifier, never free text")


def coverage_params(receipt: GraphitiCoverageReceipt | None) -> dict[str, Any]:
    """Return the ``cov_*`` Cypher parameters for the receipt, or all-``None`` when absent."""
    if receipt is None:
        return {f"cov_{name}": None for name in _PARAM_FIELDS}
    params: dict[str, Any] = {"cov_schema_version": GRAPHITI_COVERAGE_RECEIPT_SCHEMA_VERSION}
    for name in _PARAM_FIELDS[1:]:
        value = getattr(receipt, name)
        if name in ("settings_sha256", "chat_model") and value == "":
            value = None
        params[f"cov_{name}"] = value
    return params


def _validate_node(node: str) -> None:
    if _NODE_PATTERN.fullmatch(node) is None:
        raise ValueError(f"invalid Cypher node identifier {node!r}")


def coverage_set_clauses(
    node: str, bound_state: BoundState, *, clock_expr: str = "datetime()"
) -> tuple[str, ...]:
    """Return the SET clauses that write the receipt and bind it to the node's current state."""
    _validate_node(node)
    if bound_state not in _BOUND_STATES:
        raise ValueError(f"invalid bound state {bound_state!r}")
    p = f"{node}.{COVERAGE_PREFIX}"
    clauses = [f"{p}{name} = $cov_{name}" for name in _PARAM_FIELDS]
    clauses.append(
        f"{p}bound_state = CASE WHEN $cov_schema_version IS NULL THEN null ELSE '{bound_state}' END"
    )
    # clock_expr matches processing_completed_at in the same statement (Neo4j datetime() or Falkor $episode_now).
    clauses.append(f"{p}bound_at = CASE WHEN $cov_schema_version IS NULL THEN null ELSE {clock_expr} END")
    return tuple(clauses)


def coverage_current_cypher(node: str, *, native_instant: bool = False) -> str:
    """Return the predicate that is true only while the receipt is bound to the node's state."""
    _validate_node(node)
    p = f"{node}.{COVERAGE_PREFIX}"
    instant_eq = (
        f"{p}bound_at = {node}.processing_completed_at"
        if native_instant
        else (
            f"{p}bound_at.epochSeconds = {node}.processing_completed_at.epochSeconds "
            f"AND {p}bound_at.nanosecond = {node}.processing_completed_at.nanosecond"
        )
    )
    return (
        f"({p}schema_version = {GRAPHITI_COVERAGE_RECEIPT_SCHEMA_VERSION} "
        f"AND {p}bound_state = {node}.processing_state "
        f"AND {p}bound_at IS NOT NULL "
        f"AND {node}.processing_completed_at IS NOT NULL "
        f"AND {instant_eq})"
    )


def coverage_outcome_cypher(node: str, *, native_instant: bool = False) -> str:
    """Return the CASE expression that reads the receipt's outcome, or why it cannot be trusted."""
    _validate_node(node)
    cur = coverage_current_cypher(node, native_instant=native_instant)
    p = f"{node}.{COVERAGE_PREFIX}"
    return (
        f"CASE WHEN {cur} AND {node}.processing_state = 'READY' "
        f"AND {p}stage_version = $graphiti_declared_version "
        f"AND {p}outcome IN ['complete', 'no_output'] THEN {p}outcome "
        f"WHEN {cur} AND {p}stage_version <> $graphiti_declared_version THEN 'stale' "
        f"WHEN {cur} AND {node}.processing_state = 'FAILED' "
        f"AND {p}stage_version = $graphiti_declared_version "
        f"AND {p}outcome = 'failed' THEN 'failed' "
        f"WHEN {node}.processing_state IN ['PENDING', 'ENRICHING'] THEN 'stale' "
        f"ELSE 'unknown' END"
    )


__all__ = [
    "GRAPHITI_COVERAGE_RECEIPT_SCHEMA_VERSION",
    "COVERAGE_PREFIX",
    "CoverageOutcome",
    "BoundState",
    "COVERAGE_FIELDS",
    "GraphitiCoverageReceipt",
    "coverage_params",
    "coverage_set_clauses",
    "coverage_current_cypher",
    "coverage_outcome_cypher",
]
