"""Read the local proof publication. A local index never proves global absence."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, Protocol

from menhir.domain.impact import Reference, reverse_impact


class ProofReader(Protocol):
    def execute(
        self, query: str, params: dict[str, Any], *, timeout_s: float
    ) -> list[dict[str, Any]]: ...


_ANCHOR = """
MATCH (p:Entity {structure_project:$project, structure_role:'project', structure_path:'.'})
MATCH (i:ProjectIdentity {project_id:p.structure_project_id})
WHERE coalesce(i.state,'bound')='bound' AND p.proof_claim=coalesce(i.claim_generation,0)
  AND p.proof_scan_generation=i.structure_scan_generation
  AND p.partial_index=false AND p.proof_loading IS NULL
  AND p.proof_artifact IS NOT NULL AND p.proof_artifact_generation IS NOT NULL
  AND (coalesce(p.proof_bulk,false)=false OR
       (p.proof_revision IS NOT NULL AND p.proof_export_revision IS NOT NULL
        AND (coalesce(p.indexed_commit,'')='' OR p.indexed_commit=p.proof_revision)))
MATCH (t:Entity {structure_project_id:p.structure_project_id, structure_path:$target})
WHERE t.structure_role='symbol' AND t.symbol_kind IN ['theorem','lemma']
RETURN p.structure_project_id AS id, p.structure_revision AS revision,
       p.proof_claim AS claim, p.proof_scan_generation AS scan,
       p.proof_artifact AS artifact, p.proof_artifact_generation AS generation,
       p.proof_bulk AS bulk, p.proof_batch AS batch,
       p.proof_revision AS source_revision, p.proof_export_revision AS export_revision,
       t.proof_state AS state, t.proof_artifact AS source_artifact,
       t.proof_generation AS source_generation
LIMIT 2
"""

_INCOMING = """
UNWIND $keys AS key
MATCH (t:Entity {structure_project_id:$id, structure_path:key})
MATCH (s:Entity {structure_project_id:$id})-[:PROOF_USES]->(t)
WHERE t.structure_role='symbol' AND s.structure_role='symbol'
  AND s.symbol_kind IN ['theorem','lemma']
RETURN s.structure_path AS caller, key AS dependency, s.proof_state AS state,
       s.proof_generation AS source_generation, s.proof_artifact AS source_artifact
LIMIT $limit
"""


class LeanImpact:
    scope = "project-local Lean PROOF_USES"

    def __init__(self, store: ProofReader, project: str, target: str) -> None:
        self.store = store
        self.params = {"project": project, "target": target}
        self.gaps = ["unmapped intermediaries may be absent"]
        self.anchor = self._read()
        self.revision = f"scan {self.anchor.get('scan', '?')}"
        if (
            self.anchor.get("bulk")
            and self.anchor["source_revision"] != self.anchor["export_revision"]
        ):
            self.gaps.append("projected across revisions")

    def _read(self) -> dict[str, Any]:
        rows = self.store.execute(_ANCHOR, self.params, timeout_s=10)
        return rows[0] if len(rows) == 1 else {}

    def _eligible(self, row: dict[str, Any]) -> bool:
        if row.get("state") == "projected" and "projected evidence" not in self.gaps:
            self.gaps.append("projected evidence")
        return (
            row.get("state") in {"current", "projected"}
            and row.get("source_generation") == self.anchor["generation"]
            and (
                self.anchor.get("bulk")
                or row.get("source_artifact") == self.anchor["artifact"]
            )
        )

    def contains(self, key: str) -> bool:
        return bool(
            self.anchor and key == self.params["target"] and self._eligible(self.anchor)
        )

    def incoming(self, keys: Sequence[str], limit: int) -> Iterable[Reference]:
        rows = self.store.execute(
            _INCOMING,
            {"id": self.anchor["id"], "keys": list(keys), "limit": limit},
            timeout_s=10,
        )
        for row in rows:
            # Rejected rows also consume the global traversal budget.
            yield Reference(
                row.get("caller") or "",
                row["dependency"],
                "uses",
                usable=bool(row.get("caller") and self._eligible(row)),
            )

    def unchanged(self) -> bool:
        return self.anchor == self._read()


def lean_impact(store: ProofReader | None, project: str, paths: list[str]) -> dict:
    if len(paths) != 1 or not paths[0].partition(".lean::")[2].strip():
        raise ValueError(
            "Use one exact Lean selector, for example Main.lean::Demo.base"
        )
    target = paths[0]
    missing = {
        "kind": "theorem_impact",
        "target": target,
        "status": "unavailable",
        "gaps": ["missing, stale or pending proof publication"],
    }
    if store is None:
        return {**missing, "gaps": ["this backend has no Lean proof reader"]}
    source = LeanImpact(store, project, target)
    if not source.contains(target):
        return missing
    return dict(kind="theorem_impact", **reverse_impact(source, target))
