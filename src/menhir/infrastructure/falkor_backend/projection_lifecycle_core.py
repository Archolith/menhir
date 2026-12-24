"""Shared constants for the Falkor projection-lifecycle modules.

Part of menhir.infrastructure.falkor_backend.projection_lifecycle; re-exported by that facade.
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger("menhir.infrastructure.falkor_backend.projection_lifecycle")


_FALKOR_INDEX_DDL: tuple[str, ...] = (
    "CREATE INDEX FOR (d:ProjectionDefinitionState) ON (d.definition_id)",
    "CREATE INDEX FOR (w:ProjectionWorkState) ON (w.work_key)",
    "CREATE INDEX FOR (w:ProjectionWorkState) ON (w.definition_id)",
    "CREATE INDEX FOR (r:ProjectionDerivationReceipt) ON (r.receipt_key)",
    "CREATE INDEX FOR (r:ProjectionDerivationReceipt) ON (r.derivation_id)",
    "CREATE INDEX FOR (p:ProjectionPreparationReport) ON (p.report_key)",
)


_CYPHER_LITERAL_OR_COMMENT_RE = re.compile(
    r"//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\"",
    re.DOTALL,
)


_CYPHER_WRITE_RE = re.compile(
    r"\b(?:CREATE|MERGE|SET|DELETE|DETACH|REMOVE|FOREACH|DROP|CALL)\b",
    re.IGNORECASE,
)


_RETAINED_PREDICATE = """w.definition_id = $definition_id
              AND w.definition_version < $below_version
              AND w.generation > coalesce(w.applied_generation,0)
              AND w.review_definition_version = w.definition_version
              AND w.review_generation = w.generation
              AND (w.quarantine_generation IS NULL OR w.quarantine_generation <> w.generation)"""


_REPORT_FIELDS = (
    "installed_version", "published", "state", "migrated", "retired", "held", "concurrent", "failed", "note",
)


# A quarantined hold is corrupt, not reviewable (#1146).
_DIRTY_TARGETS_BODY = """
            UNWIND $targets AS row
            MERGE (w:ProjectionWorkState {work_key: row.work_key})
              ON CREATE SET w.definition_id = $definition_id,
                            w.target_json = row.target_json,
                            w.generation = 0,
                            w.applied_generation = 0,
                            w.created_at = $now
            WITH w, row, coalesce(w.review_generation = w.generation
                             AND w.review_definition_version = w.definition_version
                             AND w.generation > coalesce(w.applied_generation, 0)
                             AND NOT coalesce(w.quarantine_generation = w.generation, false), false) AS retained
            FOREACH (item IN CASE WHEN retained THEN [] ELSE [w] END |
              SET item.target_json = CASE
                    WHEN w.definition_id = $definition_id AND w.quarantine_generation = w.generation
                    THEN row.target_json
                    ELSE w.target_json
                END,
                item.definition_version = $definition_version,
                item.generation = coalesce(item.generation, 0) + 1,
                item.target_present = $target_present,
                item.reason = $reason,
                item.dirty_at = $now,
                item.certified_definition_version = null,
                item.certified_generation = null,
                item.certified_projection_hash = null,
                item.certified_derivation_id = null,
                item.certified_receipt_key = null,
                item.certified_at = null
            )
"""


_DIRTY_TARGETS_RETURN = """
            RETURN w.work_key AS work_key,
                   w.definition_id AS definition_id,
                   w.definition_version AS definition_version,
                   w.target_json AS target_json,
                   w.generation AS generation,
                   w.target_present AS target_present,
                   w.reason AS reason,
                   retained AS retained_for_review
"""


_DIRTY_TARGETS_COUNT = "CASE WHEN retained THEN 0 ELSE 1 END"


_DEFINITION_GUARD = """
            MATCH (d:ProjectionDefinitionState {definition_id: $definition_id})
            WHERE d.current_version = $definition_version
            SET d.coordination_epoch = coalesce(d.coordination_epoch, 0) + 1
"""
