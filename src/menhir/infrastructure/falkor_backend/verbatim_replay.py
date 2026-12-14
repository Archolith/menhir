"""Verbatim replay carry and replay writes.

Part of FalkorBackend; composed by menhir.infrastructure.falkor_backend.
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from menhir.infrastructure.graph_backend import GraphBackend

from menhir.infrastructure.base.graph_writes import (
    REPLAY_TURN_INSTANTS,
    carry_replay_evidence,
    write_replay_loose_turns,
    write_replay_verbatim_episodes,
)
from menhir.infrastructure.falkor_backend.core import (
    _EPISODE_REPLAY_INSTANTS,
    _typed_replay_instants,
)

class VerbatimReplayMixin:
    """Verbatim replay carry and replay writes."""

    def carry_verbatim_replay(self, target: GraphBackend, namespace: str) -> int:
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
        from menhir.domain.verbatim_skip_status import verbatim_skipped_cypher

        # Falkor cannot negate a relationship pattern inside WHERE, so probe admission via
        # OPTIONAL MATCH and keep only turns with no ADMITTED_ON owner.
        loose = [
            r["turn"]
            for r in self._store.execute(
                f"MATCH (t:TurnEvidence) WHERE {tenant_scope_cypher('t')} AND t.turn_id IS NOT NULL "
                "OPTIONAL MATCH (t)<-[r:ADMITTED_ON]-() "
                "WITH t, r WHERE r IS NULL "
                "RETURN properties(t) AS turn",
                params=tenant_scope_params(namespace),
            )
            or []
        ]
        rows = self._store.execute(
            f"MATCH (n:Episodic) WHERE {tenant_scope_cypher('n')} AND {verbatim_skipped_cypher('n')} "
            "OPTIONAL MATCH (n)-[:ADMITTED_ON]->(t:TurnEvidence) "
            "RETURN properties(n) AS node, "
            "[x IN collect(t) WHERE x IS NOT NULL | properties(x)] AS turns",
            params=tenant_scope_params(namespace),
        ) or []
        if target.name == self.name:
            return carry_replay_evidence(target, loose, rows)
        return carry_replay_evidence(
            target, loose, rows,
            episode_properties=partial(_typed_replay_instants, fields=_EPISODE_REPLAY_INSTANTS),
            turn_properties=partial(_typed_replay_instants, fields=REPLAY_TURN_INSTANTS),
        )

    def write_replay_loose_turns(self, turns: list[dict[str, Any]]) -> None:
        write_replay_loose_turns(self._store.execute, turns)

    def ready_replay_projections(self, uuids: list[str]) -> set[str]:
        rows = self._store.execute(
            "UNWIND $us AS u MATCH (p:Episodic {uuid: u}) WHERE p.processing_state = 'READY' "
            "RETURN p.uuid AS uuid",
            params={"us": uuids},
        )
        return {r["uuid"] for r in (rows or [])}

    def write_replay_verbatim_episodes(self, batch: list[dict[str, Any]]) -> None:
        write_replay_verbatim_episodes(self._store.execute, batch)
