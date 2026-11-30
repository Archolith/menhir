"""Registered compatibility decisions between ingestion stage contract versions (ADR 0011)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, get_args

from menhir.domain.ingest_manifest import Action

Decision = Literal[
    "compatible",
    "deterministic_migration",
    "reembed",
    "targeted_model_replay",
    "unsupported",
]
#: A registry entry covers a stage contract or the graph schema version.
Subject = Literal[
    "source",
    "graphiti",
    "admission",
    "embeddings",
    "consolidation",
    "projections",
    "graph_schema",
]

#: The planner action for each decision. ``None`` means the normal reuse checks still apply.
DECISION_ACTION: dict[Decision, Action | None] = {
    "compatible": None,
    "deterministic_migration": "transform",
    "reembed": "reembed",
    "targeted_model_replay": "model_replay",
    "unsupported": "blocked",
}
_MIGRATING: frozenset[Decision] = frozenset(
    {"deterministic_migration", "reembed", "targeted_model_replay"}
)


@dataclass(frozen=True)
class CompatibilityDecision:
    """One reviewed decision for a version transition, with the evidence that supports it."""

    subject: Subject
    from_version: str
    to_version: str
    decision: Decision
    evidence: str
    reason: str
    migration: str | None = None
    # When false, this stage's work does not force work on its dependents.
    propagates: bool = True

    def __post_init__(self) -> None:
        if self.subject not in get_args(Subject):
            raise ValueError(f"unknown compatibility subject {self.subject!r}")
        if self.decision not in DECISION_ACTION:
            raise ValueError(f"unknown compatibility decision {self.decision!r}")
        if self.from_version == self.to_version:
            raise ValueError("a compatibility decision needs two different versions")
        if not self.evidence.strip() or not self.reason.strip():
            raise ValueError("a compatibility decision needs evidence and a reason")
        if self.decision in _MIGRATING and not (self.migration or "").strip():
            raise ValueError(f"a {self.decision} decision must name its migration")
        if self.decision not in _MIGRATING and self.migration is not None:
            raise ValueError(f"a {self.decision} decision cannot name a migration")
        if self.subject == "graph_schema" and self.decision not in {
            "compatible",
            "unsupported",
        }:
            raise ValueError("graph schema decisions are compatible or unsupported")
        if not self.propagates and self.decision not in _MIGRATING:
            raise ValueError(f"a {self.decision} decision has no migration to contain")


@dataclass(frozen=True)
class CompatibilityRegistry:
    entries: tuple[CompatibilityDecision, ...] = ()
    _index: dict[tuple[str, str, str], CompatibilityDecision] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        # A caller's list could change after the duplicate check; hold an immutable copy.
        object.__setattr__(self, "entries", tuple(self.entries))
        index: dict[tuple[str, str, str], CompatibilityDecision] = {}
        for entry in self.entries:
            key = (entry.subject, entry.from_version, entry.to_version)
            if key in index:
                raise ValueError(f"duplicate compatibility decision for {key}")
            index[key] = entry
        object.__setattr__(self, "_index", index)

    def lookup(
        self, subject: Subject, from_version: str, to_version: str
    ) -> CompatibilityDecision | None:
        return self._index.get((subject, from_version, to_version))
