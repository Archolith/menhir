"""Erasure test grid (#895): registry of boxes, outcomes and graph planters.

A *box* is ``(store, holder, discriminator, property, erase_kind, engine)``.  Every box
has exactly one outcome in :func:`box_outcomes`: :class:`Gone`, :class:`Kept`,
:class:`Gap`, :class:`NotApplicable` or :class:`Undecided`.  A :class:`Gap` is a known
leak that names its issue; the online run fails once the leak is fixed, so the entry has
to be removed with the fix.  :class:`Undecided` fails ``test_no_box_is_undecided``.

:class:`Kept` and :class:`Gap` name the exact planted variants that may survive.  One box
can hold several records, so a surviving neighbour must not hide a leaked or lost one.

The box rows are written out literally, never derived from ``GRAPH_TEXT_INVENTORY`` or
``CONTENT_COLUMNS``; ``tests/test_erase_grid_registry.py`` compares the literal rows with
both inventories so a new inventoried property fails the offline check.

Graph planters write through ``repo.execute`` with dialect-aware Cypher so the same plant
runs on Neo4j and FalkorDB.  Text markers are plain alphanumeric and globally distinct;
vectors and hashes record their expected value instead of a text marker.  Sidecar planters
write real rows into a built SQLite sidecar (``SIDECAR_PLANTERS`` keyed by
``(table, column)``) so the purge can be exercised without a graph.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
import sqlite3
import struct
import uuid as uuidlib
import zlib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from menhir.domain.candidate_write import TURN_ID_NAMESPACE
from menhir.domain.graphiti_observation import OBSERVATION_SCHEMA_ID
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
from menhir.infrastructure.graph_text_inventory import ABSORBED_BLOCK_SEPARATOR
from tests._erasure_canary import (
    GraphRecord,
    Hit,
    snapshot_diff,
    value_matches,
    vector_matches,
)
from tests._sidecar_fixture import ensure_sidecar_tables

# --------------------------------------------------------------------------- definitions

ERASE_KINDS: tuple[str, ...] = (
    "memory",
    "entity",
    "absent",
    "namespace",
    "namespace_after_loss",
)
ENGINES: tuple[str, ...] = ("neo4j", "falkor")

BoxKey = tuple[str, str, str, str, str, str]
BoxRow = tuple[str, str, str, str]  # (store, holder, discriminator, property)

DEFAULT_VECTOR_DIMENSION = 4
_CANONICAL_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


@dataclass(frozen=True)
class Gone:
    reason: str
    kind: str = "GONE"


@dataclass(frozen=True)
class Kept:
    """Every variant in ``kept_variants`` must survive.

    The text belongs to something else, or (as the reason says) no running store can hold it.
    """

    reason: str
    kept_variants: tuple[str, ...]
    kind: str = "KEPT"


@dataclass(frozen=True)
class Gap:
    """Known leak: ``gap_variants`` survive today and must not once ``ref`` is fixed.

    ``kept_variants`` are other records of the same box that rightly survive.
    """

    ref: str
    reason: str
    gap_variants: tuple[str, ...]
    kept_variants: tuple[str, ...] = ()
    kind: str = "GAP"


@dataclass(frozen=True)
class NotApplicable:
    reason: str
    kind: str = "NA"


@dataclass(frozen=True)
class Undecided:
    question: str
    kind: str = "UNDECIDED"


Outcome = Gone | Kept | Gap | NotApplicable | Undecided

#: The issue that tracks every known gap in this registry.
GAP_REF = "#895"


def gone(reason: str) -> Gone:
    return Gone(reason)


def kept(reason: str, *variants: str) -> Kept:
    return Kept(reason, variants)


def na(reason: str) -> NotApplicable:
    return NotApplicable(reason)


def undecided(question: str) -> Undecided:
    return Undecided(question)


def gap(reason: str, *variants: str, kept_variants: tuple[str, ...] = ()) -> Gap:
    return Gap(GAP_REF, reason, variants, kept_variants)


# --------------------------------------------------------------------------- literal rows

#: One row per (entry, text property) of GRAPH_TEXT_INVENTORY.  Written out by hand.
GRAPH_BOX_ROWS: tuple[tuple[str, str, str], ...] = (
    ("Episodic", "", "content"),
    ("Episodic", "", "preference_key"),
    ("Episodic", "", "preference_json"),
    ("Episodic", "", "source_description"),
    ("Episodic", "", "name"),
    ("Entity", "", "summary"),
    ("Entity", "", "content"),
    ("Entity", "", "candidate_projects"),
    ("Entity", "", "preference_key"),
    ("Entity", "", "preference_json"),
    ("Entity", "", "original_content"),
    ("Entity", "", "compressed_summary_sha256"),
    ("Entity", "", "view_name"),
    ("Entity", "", "view_summary"),
    ("Entity", "", "attributes"),
    ("Entity", "", "content_embedding"),
    ("Entity", "", "merge_audit"),
    ("Entity", "", "candidate_notes"),
    ("Entity", "", "candidate_structured"),
    ("Entity", "raw_capture_for", "content"),
    ("Entity", "raw_capture_for", "name"),
    ("RELATES_TO", "", "fact"),
    ("RELATES_TO", "", "fact_embedding"),
    ("RELATES_TO", "", "name"),
    ("RELATES_TO", "", "time_expression"),
    ("TurnEvidence", "", "text"),
    ("TypedAssertion", "", "stated_span"),
    ("TypedAssertion", "", "value"),
    ("TypedAssertion", "", "value_json"),
    ("TypedAssertion", "", "subject_display"),
    ("EdgeInvalidationConflict", "", "kept_fact"),
    ("EdgeInvalidationConflict", "", "cause_fact"),
    ("Entity", "merge_audit", "merge_audit"),
    ("MENTIONS", "", "surfaces"),
    ("Todo", "", "content"),
    ("Todo", "", "code_ref"),
    ("TodoLocation", "", "raw_segment"),
    ("TodoLocation", "", "path"),
    ("TodoLocation", "", "symbol"),
    ("WorkArtifact", "", "title"),
    ("WorkArtifact", "", "status_raw"),
    ("WorkArtifact", "", "status_unresolved_reason"),
    ("ArtifactSource", "", "locator_repository"),
    ("ArtifactSource", "", "locator_path"),
    ("ArtifactLocation", "", "raw_segment"),
    ("ArtifactLocation", "", "path"),
    ("ArtifactLocation", "", "symbol"),
    ("ArtifactDeclaration", "", "raw_target"),
    ("OpenQuestion", "", "text"),
    ("OpenQuestion", "", "raw_segment"),
    ("StaleAnchorVerification", "", "notes"),
    ("StaleAnchorVerification", "", "path"),
    ("StaleAnchorVerification", "", "basis"),
    ("Evidence", "", "note"),
    ("Evidence", "", "ref"),
    ("EvidencePublicationIntent", "", "expected_name"),
    ("EvidencePublicationIntent", "", "source_description"),
    ("ViewProjectionRepair", "", "view_key"),
    ("ViewProjectionRepair", "", "predicate"),
    ("ViewProjectionRepair", "", "domain"),
    ("ViewProjectionRepair", "", "claimed_view_key"),
    ("ViewProjectionRepair", "", "claimed_predicate"),
    ("ViewProjectionRepair", "", "claimed_domain"),
)

#: One row per CONTENT_COLUMNS entry: holder=table, discriminator="", property=column.
SIDECAR_BOX_ROWS: tuple[tuple[str, str, str], ...] = (
    ("pending_actions", "", "context"),
    ("pending_actions", "", "failure_reason"),
    ("memory_revisions", "", "old_value"),
    ("memory_revisions", "", "new_value"),
    ("lifecycle_actions", "", "notes"),
    ("merge_audit", "", "snapshot_json"),
    ("mcp_events", "", "payload_preview"),
    ("mcp_events", "", "error"),
    ("recall_lab_runs", "", "query"),
    ("recall_lab_runs", "", "arms_json"),
    ("recall_lab_runs", "", "request_json"),
    ("recall_lab_runs", "", "result_json"),
    ("recall_query_log", "", "query"),
    ("extraction_lab_runs", "", "current_message"),
    ("extraction_lab_runs", "", "arms_json"),
    ("extraction_lab_runs", "", "request_json"),
    ("extraction_lab_runs", "", "result_json"),
    ("failure_events", "", "details_json"),
    ("failure_events", "", "error"),
    ("episode_task_events", "", "details_json"),
    ("lifecycle_events", "", "details_json"),
    ("llm_usage_events", "", "provider_usage_json"),
    ("llm_usage_events", "", "error"),
    ("recall_receipts", "", "reason"),
    ("graph_operations", "", "before_snapshot_json"),
    ("graph_operations", "", "last_error"),
    ("graphiti_observations", "", "payload"),
    ("graphiti_replay_vectors", "", "vector"),
)

#: One planter per CONTENT_COLUMNS entry, keyed by (table, column); filled below the definitions.
SIDECAR_PLANTERS: dict[tuple[str, str], Any] = {}


# --------------------------------------------------------------------------- graph outcomes

_EPISODIC = (
    gone(
        "Memory erase DETACH DELETEs a finished target :Episodic "
        "(memory_queries_erasure.py:869-870); the tombstone branch also removes content (:810)."
    ),
    kept(
        "An entity erase selects the Entity uuid and its evidence, not an unrelated mentioning "
        ":Episodic (memory_queries_erasure.py:773-775, 128).",
        "target",
    ),
    gone(
        "A leftover queue node whose resolved_episode_uuid names the absent target is resolved "
        "into the erase targets (episode_lifecycle_twins.py:77-104) and deleted."
    ),
    gone(
        "Namespace erase deletes every :Episodic in the silo "
        "(namespace_erase_scope.py:21; memory_queries_core.py:60-64)."
    ),
    gone(
        "Namespace erase deletes every remaining :Episodic in the silo "
        "(namespace_erase_scope.py:21)."
    ),
)

_ENTITY_OPEN_ALL_GONE = (
    gone(
        "A derived candidate Entity is deleted or scrubbed: keep_only removes every "
        "non-structural key, summary is blanked and content nulled "
        "(memory_queries_derived.py:544-562, 138-220)."
    ),
    gone("The target :Entity is DETACH DELETEd by the cascade (memory_queries_erasure.py:802-805)."),
    None,  # absent: per property
    gone(
        "Namespace erase matches the Entity by n.group_id = $group_id "
        "(namespace_erase_scope.py:20) and DETACH DELETEs it (memory_queries_namespace_erase.py:893)."
    ),
    gone(
        "Namespace erase deletes the merged survivor Entity by n.group_id = $group_id "
        "(namespace_erase_scope.py:20; memory_queries_namespace_erase.py:893)."
    ),
)

_ABSENT_VIEW_TEXT = gap(
    "The absent branch clears this property on an absorbed-block holder "
    "(memory_queries_derived.py:179, 365-373), but a View whose view_subject_uuid is a leftover "
    "raw capture is not matched by _absent_view_predicate (memory_queries_erasure.py:337-353).",
    "raw_capture_subject_view",
)
_ABSENT_VIEW_NAMES = gap(
    "A View whose view_subject_uuid is a leftover raw capture is not matched by "
    "_absent_view_predicate (memory_queries_erasure.py:337-353). The absorbed-block holder is a "
    "different, surviving Entity and keeps its own names (memory_queries_derived.py:178-189).",
    "raw_capture_subject_view",
    kept_variants=("absorbed_block",),
)
_ABSORBED_ORIGINAL = gone(
    "The absent ledge holder scrub cuts the absorbed block from original_content "
    "(memory_queries_derived.py:180, 215-220, 365-373) in the absent edge statement."
)
_ABSORBED_OWN_TEXT = kept(
    "The absorbed-block holder is a different, surviving Entity: the scrub cuts the erased block "
    "and what was derived from it, and leaves the holder's own properties, as it does for a live "
    "target (memory_queries_derived.py:178-189).",
    "absorbed_block",
)
_ABSORBED_VECTOR = gone(
    "The absent holder scrub REMOVEs content_embedding "
    "(memory_queries_derived.py:187, 365-386)."
)


def _entity_open_outcomes(prop: str) -> tuple[Outcome, ...]:
    absent = {
        "summary": _ABSENT_VIEW_TEXT,
        "content": _ABSENT_VIEW_TEXT,
        "view_name": _ABSENT_VIEW_NAMES,
        "view_summary": _ABSENT_VIEW_NAMES,
        "original_content": _ABSORBED_ORIGINAL,
        "content_embedding": _ABSORBED_VECTOR,
    }.get(prop, _ABSORBED_OWN_TEXT)
    memory, entity, _none, namespace, after_loss = _ENTITY_OPEN_ALL_GONE
    assert memory is not None and entity is not None
    assert namespace is not None and after_loss is not None
    return (memory, entity, absent, namespace, after_loss)


_RAW_CAPTURE = (
    gone(
        "raw_capture_for = $erased_uuids is matched and DETACH DELETEd by the derived entity "
        "write (memory_queries_derived.py:579-589)."
    ),
    kept(
        "raw_capture_for names an :Episodic uuid, not the erased Entity, so an entity erase "
        "never selects the raw capture (memory_queries_derived.py:580-569; "
        "episode_lifecycle_twins.py:247-255).",
        "raw",
    ),
    gone(
        "The absent raw-capture statement deletes rc where raw_capture_for IN $erased_uuids "
        "(memory_queries_derived.py:413-456; memory_queries_erasure.py:222-232)."
    ),
    gone(
        "Namespace erase deletes the raw capture Entity by n.group_id = $group_id "
        "(namespace_erase_scope.py:20)."
    ),
    gone(
        "Namespace erase deletes the raw capture Entity by n.group_id = $group_id "
        "(namespace_erase_scope.py:20)."
    ),
)

_RELATES_TO_SCRUB = (
    gone(
        "Dead hit edges are DELETEd and live ones scrub fact/fact_embedding/time_* "
        "(memory_queries_derived.py:272-279, 299)."
    ),
    gone(
        "Every RELATES_TO edge incident to the target Entity is in node_edges and DELETEd "
        "(memory_queries_derived.py:234-229, 244-263, 299)."
    ),
    gone(
        "The absent edge statement deletes dead hit edges and scrubs live ones "
        "(memory_queries_derived.py:389-387, 261-279); raw-capture edges drop with their "
        "endpoint (memory_queries_derived.py:589-589)."
    ),
    gone(
        "Namespace erase deletes the Entity endpoints, so their RELATES_TO edges die with them "
        "(namespace_erase_scope.py:20; memory_queries_namespace_erase.py:893)."
    ),
    gone(
        "Namespace erase deletes the Entity endpoints, so their RELATES_TO edges die with them "
        "(namespace_erase_scope.py:20; memory_queries_namespace_erase.py:893)."
    ),
)
_RELATES_TO_NAME = (
    kept(
        "A live edge still has other sources; its name is the relation label, and "
        "_derived_edge_body clears fact/fact_embedding and PRESERVED_EDGE_ATTRIBUTES only "
        "(memory_queries_derived.py:278-279; anchored_time_persist.py:68).",
        "live",
    ),
    _RELATES_TO_SCRUB[1],
    kept(
        "A live edge still has other sources; its name is the relation label, and the scrub "
        "clears fact/fact_embedding/time_* only (memory_queries_derived.py:278-279, 378-387).",
        "absent_live",
    ),
    _RELATES_TO_SCRUB[3],
    _RELATES_TO_SCRUB[4],
)
_TURN_EVIDENCE = (
    gone(
        "An ADMITTED_ON turn of the target episode is resolved into the erase targets "
        "(episode_lifecycle_twins.py:247-315) and its :TurnEvidence is DETACH DELETEd "
        "(memory_queries_erasure.py:873-876)."
    ),
    gone(
        "A candidate Entity's deterministic TurnEvidence turn_id (candidate_write.py:138) is "
        "resolved when candidate_structured is set (episode_lifecycle_twins.py:264-288) and "
        "deleted (memory_queries_erasure.py:873-876)."
    ),
    gap(
        "An ADMITTED_ON turn with a turn_id different from the absent uuid is left after its "
        "Episodic is gone: erase_target_namespace_keys finds no namespace for the absent uuid "
        "(memory_queries_erasure.py:64-74), the absent branch cleans only Views, notes, derived "
        "edges and raw captures (memory_queries_erasure.py:129-138, 193-243), and the cascade "
        "deletes a TurnEvidence only when its turn_id equals the target uuid "
        "(memory_queries_erasure.py:663-664, 719, 775, 874). Once the Episodic is gone nothing in "
        "the graph names the turn, so its id must be recorded when the Episodic leaves. A turn "
        "still linked to a leftover queue node is resolved through that node and deleted.",
        "turn",
    ),
    gone(
        "Namespace erase deletes :TurnEvidence in the silo (namespace_erase_scope.py:25) and "
        "purge_turn_evidence deletes the logical namespace "
        "(memory_graph_adapter_turn_evidence.py:79-83)."
    ),
    gone(
        "Namespace erase deletes :TurnEvidence in the silo (namespace_erase_scope.py:25) and "
        "purge_turn_evidence deletes the logical namespace "
        "(memory_graph_adapter_turn_evidence.py:79-83)."
    ),
)
_TYPED_ASSERTION = (
    gone(
        "TypedAssertion nodes matching assertion_id/episode_uuid/subject_uuid or admitted "
        "evidence are DETACH DELETEd (memory_queries_erasure.py:55-57, 688-709)."
    ),
    gone(
        "A TypedAssertion whose subject_uuid is the erased Entity is DETACH DELETEd "
        "(memory_queries_erasure.py:55-57, 688-709)."
    ),
    gone(
        "The assertion resolves the target namespace through erase_target_namespace_keys "
        "(memory_queries_erasure.py:78-82), so the full cascade deletes it "
        "(memory_queries_erasure.py:688-709)."
    ),
    gone(
        "Namespace erase deletes :TypedAssertion in the silo "
        "(namespace_erase_scope.py:22; memory_queries_namespace_erase.py:893)."
    ),
    gone(
        "Namespace erase deletes :TypedAssertion in the silo "
        "(namespace_erase_scope.py:22; memory_queries_namespace_erase.py:893)."
    ),
)
_CONFLICT = (
    gone(
        "A conflict whose kept/cause edge dies, cause_episode_uuids or endpoint_uuids names "
        "the erased uuid is DETACH DELETEd (memory_queries_derived.py:315-313)."
    ),
    gone(
        "A conflict naming the target Entity in endpoint_uuids or a dropped incident edge is "
        "DETACH DELETEd (memory_queries_derived.py:315-313, 223-263)."
    ),
    gone(
        "The absent edge cleanup deletes conflicts on dropped edges/episodes/endpoints "
        "(memory_queries_derived.py:315-313, 378-387) and the raw-capture cleanup deletes "
        "conflicts on dropped edges (memory_queries_derived.py:604-598)."
    ),
    gone(
        "Namespace erase matches EdgeInvalidationConflict by n.group_id = $group_id "
        "(namespace_erase_scope.py:20; memory_queries_namespace_erase.py:893)."
    ),
    gone(
        "Namespace erase matches EdgeInvalidationConflict by n.group_id = $group_id "
        "(namespace_erase_scope.py:20; memory_queries_namespace_erase.py:893)."
    ),
)
_MERGE_AUDIT_NEEDLE = (
    gone(
        "scrub_merge_audit_for_episodes tombstones an entry whose parsed leaf equals an erased "
        "uuid (memory_queries_namespace_erase.py:339-451; erasure_coordinator.py:2330-2379)."
    ),
    gone(
        "scrub_merge_audit_for_episodes tombstones an entry whose parsed leaf equals an erased "
        "uuid (memory_queries_namespace_erase.py:339-451; erasure_coordinator.py:2330-2379)."
    ),
    gone(
        "The scrub runs after the per-target loop even for an absent target "
        "(erasure_coordinator.py:2330-2379; memory_queries_namespace_erase.py:373-442)."
    ),
    gone(
        "Namespace erase deletes the survivor Entity by n.group_id = $group_id "
        "(namespace_erase_scope.py:20)."
    ),
    gone(
        "Namespace erase deletes the survivor Entity by n.group_id = $group_id "
        "(namespace_erase_scope.py:20)."
    ),
)
_MENTIONS = (
    gone(
        "The MENTIONS edge from the target :Episodic dies with its DETACH DELETE "
        "(memory_queries_erasure.py:869-870)."
    ),
    gone(
        "The MENTIONS edge pointing at the target Entity dies with its DETACH DELETE "
        "(memory_queries_erasure.py:802-805)."
    ),
    kept(
        "The absent branch touches only RELATES_TO edges, raw captures, conflicts, Views and "
        "notes (memory_queries_erasure.py:193-243); a MENTIONS edge of live episodes is "
        "unrelated and kept.",
        "absent_unrelated",
    ),
    gone(
        "Namespace erase deletes both :Episodic and :Entity endpoints, so their MENTIONS edges "
        "die (namespace_erase_scope.py:20-21; memory_queries_namespace_erase.py:893)."
    ),
    gone(
        "Namespace erase deletes both :Episodic and :Entity endpoints, so their MENTIONS edges "
        "die (namespace_erase_scope.py:20-21; memory_queries_namespace_erase.py:893)."
    ),
)


def _closure_owned(direct: bool, variant: str) -> tuple[Outcome, ...]:
    memory_reason = (
        "Not selected by a memory erase: owned Todo and work-artifact records are only reached "
        "by the namespace seal closure (memory_queries_core.py:92-110; "
        "graph_text_inventory.py:287-287)."
    )
    entity_reason = (
        "Not selected by an entity erase: owned Todo and work-artifact records are only reached "
        "by the namespace seal closure (memory_queries_core.py:92-110; "
        "graph_text_inventory.py:287-287)."
    )
    absent_reason = (
        "The absent branch has no Todo/work-artifact selector (memory_queries_erasure.py:193-243); "
        "the record is unrelated and kept."
    )
    namespace_reason = (
        "Namespace erase deletes the owner Todo/WorkArtifact by its silo key "
        "(memory_queries_core.py:60-64) and its subordinates through the seal closure "
        "(memory_queries_core.py:92-110)."
        if direct
        else "Namespace erase deletes the subordinate through its doomed Todo/WorkArtifact owner "
        "(memory_queries_core.py:92-110; memory_queries_namespace_erase.py:68-82)."
    )
    return (
        kept(memory_reason, variant),
        kept(entity_reason, variant),
        kept(absent_reason, variant),
        gone(namespace_reason),
        gone(namespace_reason),
    )


_CLOSURE_OWNED = {
    "Todo": _closure_owned(True, "todo"),
    "WorkArtifact": _closure_owned(True, "artifact"),
    "TodoLocation": _closure_owned(False, "todo_loc"),
    "ArtifactSource": _closure_owned(False, "artifact_source"),
    "ArtifactLocation": _closure_owned(False, "artifact_loc"),
    "ArtifactDeclaration": _closure_owned(False, "artifact_decl"),
    "OpenQuestion": _closure_owned(False, "artifact_question"),
}
_STALE_NOTE = (
    gone(
        "Notes whose memory_uuid is the target or a deleted derived entity are DETACH DELETEd "
        "(memory_queries_erasure.py:738-746)."
    ),
    gone(
        "Notes whose memory_uuid is the target Entity are DETACH DELETEd "
        "(memory_queries_erasure.py:738-746)."
    ),
    gone(
        "The absent note statement deletes notes whose memory_uuid is the erased uuid or a "
        "dropped raw capture (memory_queries_erasure.py:246-284)."
    ),
    gone(
        "Namespace erase deletes :StaleAnchorVerification in the silo and notes on doomed "
        "memories (namespace_erase_scope.py:24; memory_queries_namespace_erase.py:885-892)."
    ),
    gone(
        "Namespace erase deletes :StaleAnchorVerification in the silo and notes on doomed "
        "memories (namespace_erase_scope.py:24; memory_queries_namespace_erase.py:885-892)."
    ),
)
# Dormant: only create_artifact writes :Evidence (artifact_repository.py:96-121), and its one
# caller, ArtifactService.capture (artifact_service.py:61-95), has no caller in src.
_EVIDENCE = (
    kept(
        "Evidence belongs to an artifact Entity (artifact_repository.py:96-121). An artifact is "
        "never derived from the erased episode (memory_queries_derived.py:476), so a memory "
        "erase leaves both.",
        "evidence",
    ),
    gone(
        "Evidence supported only by the target Entity (no other SUPPORTED_BY owner) is DETACH "
        "DELETEd (memory_queries_erasure.py:747-764)."
    ),
    gap(
        "Dormant: nothing in src calls ArtifactService.capture (artifact_service.py:61-95), the "
        "only way to write Evidence. If it is switched on, the absent branch has no Evidence "
        "cleanup (memory_queries_erasure.py:193-243), so Evidence of a gone artifact stays.",
        "evidence",
    ),
    gone(
        "Namespace erase deletes Evidence reached as a subordinate of a doomed Entity through "
        "SUPPORTED_BY (memory_queries_core.py:92-110; memory_queries_namespace_erase.py:68-82)."
    ),
    gap(
        "Dormant: nothing in src calls ArtifactService.capture (artifact_service.py:61-95), the "
        "only way to write Evidence. If it is switched on, a merge may absorb an artifact "
        "(correlation_queries.py:80-101 has no is_artifact filter) and leave its Evidence without "
        "an owner (correlation_queries_merge.py:436-457), which is the only way a namespace erase "
        "reaches it (memory_queries_core.py:96-107).",
        "evidence",
    ),
)
_PUBLICATION_INTENT_LEFT = gap(
    "No memory erase selects :EvidencePublicationIntent: only a namespace erase does, by "
    "group_id (namespace_erase_scope.py:20). Its expected_name and source_description come from "
    "the episode (enrichment_steps_extraction.py:192-201). Nothing writes one today: begin "
    "requires services no caller supplies (view_write_repository_anchors.py:84-86).",
    "intent",
)
_PUBLICATION_INTENT = (
    _PUBLICATION_INTENT_LEFT,
    kept(
        "The intent belongs to an episode, not to the erased Entity "
        "(enrichment_steps_extraction.py:192-201).",
        "intent",
    ),
    _PUBLICATION_INTENT_LEFT,
    *(
        gone("Namespace erase deletes the intent by its group_id (namespace_erase_scope.py:20)."),
    ) * 2,
)
_VIEW_REPAIR_LEFT = kept(
    "An erase does not touch receipts written before the erase writers stopped storing names; "
    "every normal start clears them (bootstrap.py:490), which the grid checks after the erases. "
    "Receipts written today hold no names: they keep view_key only for scalar kinds, where it is "
    "namespace, uuid and a slot hash.",
    "old_receipt",
)
_VIEW_REPAIR = (
    _VIEW_REPAIR_LEFT,
    _VIEW_REPAIR_LEFT,
    _VIEW_REPAIR_LEFT,
    *(
        gone(
            "purge_turn_evidence deletes the namespace's stale repair receipts "
            "(turn_evidence_repository_purge.py:75-81)."
        ),
    ) * 2,
)


def _graph_outcomes_for(row: tuple[str, str, str]) -> tuple[Outcome, ...]:
    holder, discriminator, prop = row
    if holder == "Episodic":
        return _EPISODIC
    if holder == "Entity" and discriminator == "":
        return _entity_open_outcomes(prop)
    if holder == "Entity" and discriminator == "raw_capture_for":
        return _RAW_CAPTURE
    if holder == "Entity" and discriminator == "merge_audit":
        return _MERGE_AUDIT_NEEDLE
    if holder == "RELATES_TO":
        return _RELATES_TO_NAME if prop == "name" else _RELATES_TO_SCRUB
    if holder == "TurnEvidence":
        return _TURN_EVIDENCE
    if holder == "TypedAssertion":
        return _TYPED_ASSERTION
    if holder == "EdgeInvalidationConflict":
        return _CONFLICT
    if holder == "MENTIONS":
        return _MENTIONS
    if holder in _CLOSURE_OWNED:
        return _CLOSURE_OWNED[holder]
    if holder == "StaleAnchorVerification":
        return _STALE_NOTE
    if holder == "Evidence":
        return _EVIDENCE
    if holder == "EvidencePublicationIntent":
        return _PUBLICATION_INTENT
    if holder == "ViewProjectionRepair":
        return _VIEW_REPAIR
    raise KeyError(f"no outcome defined for graph box row {row!r}")


# --------------------------------------------------------------------------- sidecar outcomes

_SIDECAR_ALL = gone(
    "The purge matches a subject-keyed column (erasure_purge.py:348-409) for every erase kind: "
    "uuid subjects are the targets/members and namespace subjects are supplied by namespace "
    "erase (erasure_coordinator.py:180-195, 419-422). For a namespace erase the uuid-keyed "
    "columns are also covered for items that departed the namespace before the erase."
)
_SIDECAR_NAMESPACE_GONE = gone(
    "Namespace erase supplies the namespace subject (erasure_coordinator.py:419-422) and the "
    "purge blanks the bounded column (erasure_purge.py:748-789)."
)
_SIDECAR_OPS_ALL = gone(
    "The purge matches graph_operation_subjects subject_uuid for uuid erases and member "
    "uuids for namespace erase, and blanks terminal rows "
    "(erasure_inventory.py:386-417; erasure_purge.py:371-387, 761-789)."
)
_SIDECAR_REPLAY_ALL = gone(
    "The replay index matches subject_uuid via graphiti_replay_subjects and namespace for "
    "namespace erases (erasure_inventory.py:418-443; erasure_purge.py:371-387)."
)
_SIDECAR_RECEIPT = (
    kept(
        "No running store can hold this text: opening the store sets every recall_receipts.reason "
        "to NULL and two triggers null later writes (schema_migrations.py:104-124, 407-409), so the "
        "planter has to lift them. The row is keyed only by session_id, so an erase does not clear "
        "it; it reports the column in not_covered (erasure_purge.py:741-758; "
        "erasure_coordinator.py:1186).",
        "target",
    ),
) * len(ERASE_KINDS)

_SIDECAR_NAMESPACE_LEFT = gap(
    "This namespace-keyed column carries query and retrieved memory text "
    "(erasure_inventory.py:374-384); a uuid-keyed erase supplies no namespace subject "
    "(erasure_coordinator.py:180-195), so the purge skips it (erasure_purge.py:219-225, 348-409).",
    "target",
)
_SIDECAR_NAMESPACE_ONLY = (
    _SIDECAR_NAMESPACE_LEFT,
    _SIDECAR_NAMESPACE_LEFT,
    _SIDECAR_NAMESPACE_LEFT,
    _SIDECAR_NAMESPACE_GONE,
    _SIDECAR_NAMESPACE_GONE,
)
_SIDECAR_LAB_LEFT = kept(
    "Neither lab saves runs any more (event_store_lab_runs.py:1, 17-24), and the first start of "
    "this version deletes the runs older versions saved (schema_migrations.py:573), so the planter "
    "has to write one afterwards. A row is keyed by namespace, so a uuid-keyed erase skips it.",
    "target",
)
_SIDECAR_LAB_RUNS = (_SIDECAR_LAB_LEFT,) * 3 + (_SIDECAR_NAMESPACE_GONE,) * 2
_SIDECAR_ALL_GONE = (_SIDECAR_ALL,) * len(ERASE_KINDS)


# --------------------------------------------------------------------------- registry accessor
def _sidecar_outcomes_for(row: tuple[str, str, str]) -> tuple[Outcome, ...]:
    table, _discriminator, _column = row
    if table in ("recall_lab_runs", "extraction_lab_runs"):
        return _SIDECAR_LAB_RUNS
    if table == "recall_query_log":
        return _SIDECAR_NAMESPACE_ONLY
    if table == "recall_receipts":
        return _SIDECAR_RECEIPT
    if table == "graph_operations":
        return (_SIDECAR_OPS_ALL,) * len(ERASE_KINDS)
    if table in ("graphiti_observations", "graphiti_replay_vectors"):
        return (_SIDECAR_REPLAY_ALL,) * len(ERASE_KINDS)
    return _SIDECAR_ALL_GONE


def box_outcomes() -> dict[BoxKey, Outcome]:
    """Every box key -> its exactly-one outcome.  A duplicate key raises, never merges."""
    outcomes: dict[BoxKey, Outcome] = {}
    groups = (
        ("graph", GRAPH_BOX_ROWS, _graph_outcomes_for),
        ("sidecar", SIDECAR_BOX_ROWS, _sidecar_outcomes_for),
    )
    for store, rows, chooser in groups:
        for holder, discriminator, prop in rows:
            per_kind = chooser((holder, discriminator, prop))
            if len(per_kind) != len(ERASE_KINDS):
                raise ValueError(f"{store} {holder}.{prop} has {len(per_kind)} outcomes, not 5")
            for erase_kind, outcome in zip(ERASE_KINDS, per_kind, strict=True):
                for engine in ENGINES:
                    key: BoxKey = (store, holder, discriminator, prop, erase_kind, engine)
                    if key in outcomes:
                        raise ValueError(f"duplicate grid box key {key!r}")
                    outcomes[key] = outcome
    return outcomes


def outcome_for(
    store: str,
    holder: str,
    discriminator: str,
    prop: str,
    erase_kind: str,
    engine: str,
) -> Outcome:
    return box_outcomes()[(store, holder, discriminator, prop, erase_kind, engine)]


# --------------------------------------------------------------------------- context and records


@dataclass(frozen=True)
class GridCtx:
    """Erase context: namespace plus canonical target uuids (memory episode, entity)."""

    namespace: str
    memory_uuid: str
    entity_uuid: str
    other_namespace: str | None = None
    tag: str = ""

    @property
    def other(self) -> str:
        return self.other_namespace or f"{self.namespace}-other"


@dataclass(frozen=True)
class PlantRecord:
    holder: str
    discriminator: str
    property: str
    variant: str
    scenario: str
    marker: Any
    value_kind: str  # "text" | "vector" | "hash"
    labels: tuple[str, ...]  # labels(n) or (rel_type,), or (sqlite, table) for sidecar rows
    uuid: str
    node_kind: str = "node"
    store_kind: str = "graph"
    rowid: int | None = None
    location: str = ""

    @property
    def store(self) -> str:
        return self.store_kind

    @property
    def box_row(self) -> tuple[str, str, str, str]:
        return (self.store_kind, self.holder, self.discriminator, self.property)

    @property
    def expected_value(self) -> Any:
        return self.marker

    def box_key(self, erase_kind: str, engine: str) -> BoxKey:
        return (
            self.store_kind,
            self.holder,
            self.discriminator,
            self.property,
            erase_kind,
            engine,
        )


@dataclass
class PlantBatch:
    records: list[PlantRecord] = field(default_factory=list)
    #: Planted nodes that hold no marker, so no box would show that an erase damaged them.
    unmarked_uuids: tuple[str, ...] = ()

    def __iter__(self) -> Iterator[PlantRecord]:
        return iter(self.records)

    def __len__(self) -> int:
        return len(self.records)

    def scenario(self, name: str) -> list[PlantRecord]:
        return [record for record in self.records if record.scenario == name]

    @property
    def survivor_uuids(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(record.uuid for record in self.records))

    @property
    def survivor_keys(self) -> tuple[tuple[str, str, str, str], ...]:
        return tuple(dict.fromkeys(record.box_row for record in self.records))

    # Aliases for callers that plant an unrelated survivor set from these same records.
    planted_uuids = survivor_uuids
    planted_keys = survivor_keys


# --------------------------------------------------------------------------- marker allocation

_MARKER_SEQ = itertools.count(1)


def _new_marker(prefix: str = "") -> str:
    clean = "".join(ch for ch in prefix if ch.isalnum())
    return f"GRID{clean}{next(_MARKER_SEQ):05d}"


def _vector_from_marker(marker: str, dimension: int) -> list[float]:
    "A distinctive float32-exact vector derived from the marker's sequence number."
    seq = int(marker[-5:])
    base = float(seq) * 0.25
    pattern = (base, -base, base * 0.5, -base * 0.5)
    return [pattern[index % len(pattern)] for index in range(max(1, dimension))]


def _hash_from_marker(marker: str) -> str:
    return hashlib.sha256(marker.encode("utf-8")).hexdigest()


def installed_vector_dimension(repo: Any) -> int:
    """The first installed vector index dimension if one exists, else a small spare one."""
    try:
        rows = repo.execute(
            "SHOW VECTOR INDEXES YIELD name, options RETURN name, options"
        )
    except Exception:  # noqa: BLE001 - an engine without the procedure has no index
        return DEFAULT_VECTOR_DIMENSION
    for row in rows or []:
        options = row.get("options") or {}
        if isinstance(options, Mapping):
            config = options.get("indexConfig") or options
            if isinstance(config, Mapping):
                raw = config.get("vector.dimensions") or config.get("dimensions")
                try:
                    if raw is not None and int(raw) > 0:
                        return int(raw)
                except (TypeError, ValueError):
                    pass
    return DEFAULT_VECTOR_DIMENSION


# --------------------------------------------------------------------------- planter engine

_SURVIVOR_TEXT = "survivor stay"


class _GraphPlanter:
    def __init__(self, repo: Any, ctx: GridCtx, erase_kind: str, scenario: str | None) -> None:
        self.repo = repo
        self.ctx = ctx
        self.kind = erase_kind
        self.dialect: CypherDialect = dialect_for(repo)
        self.ns = ctx.namespace
        self.other = ctx.other
        self.gone = ctx.memory_uuid
        self.entity = ctx.entity_uuid
        self.tag = ctx.tag
        self.scenario_filter = scenario
        self.dim = installed_vector_dimension(repo)
        self.records: list[PlantRecord] = []
        self.node_uuids: list[str] = []
        self._plain_a: str | None = None
        self._plain_b: str | None = None
        self._survivor_episode: str | None = None
        self._rc_main: str | None = None
        self._rc_foreign: str | None = None
        self._foreign_edge: str | None = None
        self._absorbed_entity: str | None = None
        self._main_active = self._wanted(self._main_scenario())
        self._absent_twin_active = self.kind == "absent" and self._wanted("absent_twin")
        self._assertions_active = self._wanted(self._assertion_scenario())

    def _main_scenario(self) -> str:
        return "absent" if self.kind == "absent" else self.kind

    def _assertion_scenario(self) -> str:
        return "absent_assertions" if self.kind == "absent" else self.kind

    def _wanted(self, scenario: str) -> bool:
        return self.scenario_filter is None or self.scenario_filter == scenario

    # ---------------------------------------------------------------- low-level Cypher

    def _node(
        self,
        labels: str,
        props: dict[str, Any],
        vectors: dict[str, tuple[str, list[float]]] | None = None,
    ) -> str:
        uuid = str(props["uuid"])
        params: dict[str, Any] = {"props": props, "planted_at": "2026-01-01T00:00:00Z"}
        sets = ["n += $props", f"n.created_at = {self.dialect.instant_parameter('planted_at')}"]
        for prop, (var, vector) in (vectors or {}).items():
            params[var] = list(vector)
            expr = f"vecf32(${var})" if self.dialect.native else f"${var}"
            sets.append(f"n.{prop} = {expr}")
        query = f"CREATE (n:{labels}) SET " + " SET ".join(sets)
        self.repo.execute(query, params=params)
        self.node_uuids.append(uuid)
        return uuid

    def _rel(
        self,
        source_uuid: str,
        target_uuid: str,
        rel_type: str,
        props: dict[str, Any] | None = None,
        vectors: dict[str, tuple[str, list[float]]] | None = None,
        *,
        source_labels: str = "Entity",
        target_labels: str = "Entity",
    ) -> str:
        body = dict(props or {})
        edge_uuid = str(body.setdefault("uuid", str(uuidlib.uuid4())))
        params: dict[str, Any] = {
            "src": source_uuid,
            "dst": target_uuid,
            "props": body,
            "planted_at": "2026-01-01T00:00:00Z",
        }
        sets = ["r += $props"]
        sets.append(f"r.created_at = {self.dialect.instant_parameter('planted_at')}")
        for prop, (var, vector) in (vectors or {}).items():
            params[var] = list(vector)
            expr = f"vecf32(${var})" if self.dialect.native else f"${var}"
            sets.append(f"r.{prop} = {expr}")
        query = (
            f"MATCH (a:{source_labels} {{uuid: $src}}), (b:{target_labels} {{uuid: $dst}}) "
            f"CREATE (a)-[r:{rel_type}]->(b) SET " + " SET ".join(sets)
        )
        self.repo.execute(query, params=params)
        return edge_uuid

    # ---------------------------------------------------------------- marker / record helpers

    def _mk(self, holder: str, discriminator: str, prop: str, variant: str) -> str:
        return _new_marker(self.tag)

    def _emit(
        self,
        holder: str,
        discriminator: str,
        prop: str,
        variant: str,
        marker: Any,
        labels: tuple[str, ...],
        uuid: str,
        *,
        value_kind: str = "text",
        scenario: str | None = None,
        node_kind: str = "node",
    ) -> None:
        self.records.append(
            PlantRecord(
                holder=holder,
                discriminator=discriminator,
                property=prop,
                variant=variant,
                scenario=scenario or self._main_scenario(),
                marker=marker,
                value_kind=value_kind,
                labels=labels,
                uuid=uuid,
                node_kind=node_kind,
            )
        )

    def _text_markers(
        self, holder: str, discriminator: str, props: tuple[str, ...], variant: str
    ) -> dict[str, str]:
        return {prop: self._mk(holder, discriminator, prop, variant) for prop in props}

    # ---------------------------------------------------------------- shared carriers

    def _plain_entities(self) -> tuple[str, str]:
        if self._plain_a is None:
            self._plain_a = self._node(
                "Entity",
                {
                    "uuid": str(uuidlib.uuid4()),
                    "name": "grid plain a",
                    "summary": "",
                    "group_id": self.ns,
                    "namespace": self.ns,
                    "type": "PERSON",
                },
            )
            self._plain_b = self._node(
                "Entity",
                {
                    "uuid": str(uuidlib.uuid4()),
                    "name": "grid plain b",
                    "summary": "",
                    "group_id": self.ns,
                    "namespace": self.ns,
                    "type": "PERSON",
                },
            )
        assert self._plain_b is not None
        return self._plain_a, self._plain_b

    def _survivor_episode_node(self) -> str:
        if self._survivor_episode is None:
            self._survivor_episode = self._node(
                "Episodic",
                {
                    "uuid": str(uuidlib.uuid4()),
                    "name": "grid survivor episode",
                    "content": _SURVIVOR_TEXT,
                    "source_description": "grid survivor",
                    "processing_state": "DONE",
                    "group_id": self.ns,
                    "namespace": self.ns,
                },
            )
        return self._survivor_episode

    # ---------------------------------------------------------------- targets

    def _episodic_props(self, markers: dict[str, str], ns: str) -> dict[str, Any]:
        return {
            "uuid": self._target_episode_uuid,
            "name": markers["name"],
            "content": markers["content"],
            "source_description": markers["source_description"],
            "preference_key": markers["preference_key"],
            "preference_json": json.dumps({"grid_marker": markers["preference_json"]}),
            "processing_state": "DONE",
            "namespace": ns,
            "group_id": ns,
        }

    def _entity_open_props(
        self, uuid: str, markers: dict[str, str], ns: str
    ) -> tuple[dict[str, Any], dict[str, tuple[str, list[float]]]]:
        props: dict[str, Any] = {
            "uuid": uuid,
            "name": "grid entity",
            "group_id": ns,
            "namespace": ns,
            "type": "PERSON",
            "summary": markers["summary"],
            "content": markers["content"],
            "original_content": markers["original_content"],
            "compressed_summary_sha256": markers["compressed_summary_sha256"],
            "view_name": markers["view_name"],
            "view_summary": markers["view_summary"],
            "attributes": json.dumps({"grid_marker": markers["attributes"]}),
            "merge_audit": [json.dumps({"grid_marker": markers["merge_audit"]})],
            "candidate_notes": markers["candidate_notes"],
            "candidate_projects": json.dumps([{"project": markers["candidate_projects"]}]),
            "preference_key": markers["preference_key"],
            "preference_json": json.dumps({"grid_marker": markers["preference_json"]}),
            "candidate_structured": json.dumps({"grid_marker": markers["candidate_structured"]}),
        }
        vectors = {"content_embedding": ("grid_content_embedding", markers["content_embedding"])}
        return props, vectors

    def _plant_targets(self) -> None:
        self._target_episode_uuid = self.gone
        episode_markers = self._text_markers(
            "Episodic", "", ("content", "source_description", "name", "preference_key", "preference_json"), "target"
        )
        self._node("Episodic", self._episodic_props(episode_markers, self.ns))
        for prop in ("content", "source_description", "name", "preference_key", "preference_json"):
            self._emit(
                "Episodic", "", prop, "target", episode_markers[prop], ("Episodic",), self.gone
            )

        entity_markers = self._text_markers(
            "Entity", "", (
                "summary", "content", "original_content", "compressed_summary_sha256",
                "view_name", "view_summary", "attributes", "content_embedding", "merge_audit",
                "candidate_notes", "candidate_structured", "candidate_projects", "preference_key", "preference_json",
            ), "target",
        )
        vector_marker = _vector_from_marker(entity_markers["content_embedding"], self.dim)
        props, vectors = self._entity_open_props(self.entity, entity_markers, self.ns)
        vectors = {"content_embedding": ("grid_content_embedding", vector_marker)}
        self._node("Entity", props, vectors)
        for prop in (
            "summary", "content", "original_content", "compressed_summary_sha256", "view_name",
            "view_summary", "attributes", "content_embedding", "merge_audit", "candidate_notes",
            "candidate_structured", "candidate_projects", "preference_key", "preference_json",
        ):
            marker = vector_marker if prop == "content_embedding" else entity_markers[prop]
            kind = "vector" if prop == "content_embedding" else "text"
            self._emit(
                "Entity", "", prop, "target", marker, ("Entity",), self.entity, value_kind=kind
            )

        mention_marker = self._mk("MENTIONS", "", "surfaces", "target")
        mention_edge = self._rel(
            self.gone,
            self.entity,
            "MENTIONS",
            {"uuid": str(uuidlib.uuid4()), "surfaces": [mention_marker], "group_id": self.ns},
            source_labels="Episodic",
            target_labels="Entity",
        )
        self._emit(
            "MENTIONS", "", "surfaces", "target", mention_marker, ("MENTIONS",),
            mention_edge, node_kind="relationship",
        )

    def _plant_remaining(self) -> None:
        """The text that preparation removes with the targets, on records it leaves alone.

        Without it these boxes would be empty before the namespace erase runs.
        """
        episode, entity = str(uuidlib.uuid4()), str(uuidlib.uuid4())
        episode_props = ("content", "source_description", "name", "preference_key", "preference_json")
        markers = self._text_markers("Episodic", "", episode_props, "remaining")
        self._node("Episodic", {**self._episodic_props(markers, self.ns), "uuid": episode})
        for prop in episode_props:
            self._emit("Episodic", "", prop, "remaining", markers[prop], ("Episodic",), episode)

        audit = self._mk("Entity", "", "merge_audit", "remaining")
        vector = _vector_from_marker(
            self._mk("Entity", "", "content_embedding", "remaining"), self.dim
        )
        self._node(
            "Entity",
            {
                "uuid": entity,
                "name": "grid remaining entity",
                "summary": "",
                "group_id": self.ns,
                "namespace": self.ns,
                "type": "PERSON",
                "merge_audit": [json.dumps({"grid_marker": audit})],
            },
            {"content_embedding": ("grid_content_embedding", vector)},
        )
        self._emit("Entity", "", "merge_audit", "remaining", audit, ("Entity",), entity)
        self._emit(
            "Entity", "", "content_embedding", "remaining", vector, ("Entity",), entity,
            value_kind="vector",
        )

        surfaces = self._mk("MENTIONS", "", "surfaces", "remaining")
        edge = self._rel(
            episode, entity, "MENTIONS",
            {"uuid": str(uuidlib.uuid4()), "surfaces": [surfaces], "group_id": self.ns},
            source_labels="Episodic", target_labels="Entity",
        )
        self._emit(
            "MENTIONS", "", "surfaces", "remaining", surfaces, ("MENTIONS",), edge,
            node_kind="relationship",
        )

    # ---------------------------------------------------------------- raw capture

    def _raw_capture_props(
        self,
        uuid: str,
        markers: dict[str, str],
        ns: str,
        *,
        raw_capture_for: str,
        group_id: str | None = None,
    ) -> dict[str, Any]:
        return {
            "uuid": uuid,
            "name": markers["name"],
            "content": markers["content"],
            "namespace": ns,
            "group_id": group_id or ns,
            "raw_capture": True,
            "raw_capture_for": raw_capture_for,
        }

    def _plant_raw_capture(self) -> None:
        if self.kind == "absent":
            return
        rc = str(uuidlib.uuid4())
        markers = self._text_markers("Entity", "raw_capture_for", ("content", "name"), "raw")
        self._node(
            "Entity",
            self._raw_capture_props(rc, markers, self.ns, raw_capture_for=self.gone),
        )
        for prop in ("content", "name"):
            self._emit(
                "Entity", "raw_capture_for", prop, "raw", markers[prop], ("Entity",), rc
            )

    # ---------------------------------------------------------------- RELATES_TO

    def _plant_relates_to(self) -> None:
        if self.kind == "absent":
            return
        a, b = self._plain_entities()
        fact_markers = self._text_markers(
            "RELATES_TO", "", ("fact", "fact_embedding", "name", "time_expression"), "edge"
        )
        vector_marker = _vector_from_marker(fact_markers["fact_embedding"], self.dim)
        props = {
            "uuid": str(uuidlib.uuid4()),
            "fact": fact_markers["fact"],
            "name": fact_markers["name"],
            "time_expression": fact_markers["time_expression"],
            "episodes": [],
            "group_id": self.ns,
            "namespace": self.ns,
        }
        vectors = {"fact_embedding": ("grid_fact_embedding", vector_marker)}
        if self.kind == "entity":
            source, target = self.entity, b
        else:
            source, target = a, b
            if self.kind == "memory":
                props["episodes"] = [self.gone]
        edge = self._rel(source, target, "RELATES_TO", props, vectors)
        variant = "incident_target" if self.kind == "entity" else "dead"
        self._emit(
            "RELATES_TO", "", "fact", variant, fact_markers["fact"], ("RELATES_TO",), edge,
            node_kind="relationship",
        )
        self._emit(
            "RELATES_TO", "", "fact_embedding", variant, vector_marker, ("RELATES_TO",), edge,
            value_kind="vector", node_kind="relationship",
        )
        self._emit(
            "RELATES_TO", "", "time_expression", variant, fact_markers["time_expression"],
            ("RELATES_TO",), edge, node_kind="relationship",
        )
        if self.kind == "memory":
            # A live edge shares the erased episode with a surviving one and is scrubbed.
            live_markers = self._text_markers(
                "RELATES_TO", "", ("fact", "fact_embedding", "name", "time_expression"), "live"
            )
            live_vector = _vector_from_marker(live_markers["fact_embedding"], self.dim)
            live_props = {
                "uuid": str(uuidlib.uuid4()),
                "fact": live_markers["fact"],
                "name": live_markers["name"],
                "time_expression": live_markers["time_expression"],
                "episodes": [self.gone, self._survivor_episode_node()],
                "group_id": self.ns,
                "namespace": self.ns,
            }
            live_edge = self._rel(
                a, b, "RELATES_TO", live_props,
                {"fact_embedding": ("grid_fact_embedding_live", live_vector)},
            )
            for prop in ("fact", "fact_embedding", "time_expression", "name"):
                marker = (
                    live_vector if prop == "fact_embedding" else live_markers[prop]
                )
                kind = "vector" if prop == "fact_embedding" else "text"
                self._emit(
                    "RELATES_TO", "", prop, "live", marker, ("RELATES_TO",), live_edge,
                    value_kind=kind, node_kind="relationship",
                )
        self._emit(
            "RELATES_TO", "", "name", variant, fact_markers["name"], ("RELATES_TO",), edge,
            node_kind="relationship",
        )

    # ---------------------------------------------------------------- TurnEvidence

    def _plant_turn(
        self, episode_uuid: str, variant: str, *, scenario: str | None = None
    ) -> None:
        """A captured turn that ``episode_uuid`` was admitted on."""
        marker = self._mk("TurnEvidence", "", "text", variant)
        turn_id = str(uuidlib.uuid4())
        self._node(
            "TurnEvidence",
            {
                "uuid": turn_id,
                "turn_id": turn_id,
                "turn_key": "grid:" + turn_id,
                "text": marker,
                "namespace": self.ns,
                "group_id": self.ns,
                "role": "user",
            },
        )
        self._rel(
            episode_uuid, turn_id, "ADMITTED_ON",
            {"uuid": str(uuidlib.uuid4())},
            source_labels="Episodic", target_labels="TurnEvidence",
        )
        self._emit(
            "TurnEvidence", "", "text", variant, marker, ("TurnEvidence",), turn_id,
            scenario=scenario,
        )

    def _plant_turn_evidence(self) -> None:
        if self.kind in ("memory", "absent"):
            self._plant_turn(self.gone, "turn")
            return
        marker = self._mk("TurnEvidence", "", "text", "turn")
        if self.kind == "entity":
            turn_id = str(
                uuidlib.uuid5(TURN_ID_NAMESPACE, "cand:" + self.entity)
            )
            self._node(
                "TurnEvidence",
                {
                    "uuid": turn_id,
                    "turn_id": turn_id,
                    "turn_key": "cand:" + self.entity,
                    "text": marker,
                    "namespace": self.ns,
                    "group_id": self.ns,
                    "role": "user",
                    "metadata": json.dumps({"candidate_uuid": self.entity}),
                },
            )
            uuid = turn_id
        else:
            turn_id = str(uuidlib.uuid4())
            self._node(
                "TurnEvidence",
                {
                    "uuid": turn_id,
                    "turn_id": turn_id,
                    "turn_key": "grid:" + turn_id,
                    "text": marker,
                    "namespace": self.ns,
                    "group_id": self.ns,
                    "role": "user",
                },
            )
            uuid = turn_id
        self._emit("TurnEvidence", "", "text", "turn", marker, ("TurnEvidence",), uuid)

    # ---------------------------------------------------------------- TypedAssertion

    def _plant_assertions(self) -> None:
        if not self._assertions_active:
            return
        scenario = self._assertion_scenario()
        markers = self._text_markers(
            "TypedAssertion", "",
            ("stated_span", "value", "value_json", "subject_display"), "assertion",
        )
        assertion_id = str(uuidlib.uuid4())
        episode_uuid = self.gone if self.kind in ("memory", "absent") else str(uuidlib.uuid4())
        subject_uuid = self.entity
        uuid = str(uuidlib.uuid4())
        self._node(
            "TypedAssertion",
            {
                "uuid": uuid,
                "assertion_id": assertion_id,
                "episode_uuid": episode_uuid,
                "subject_uuid": subject_uuid,
                "subject_display": markers["subject_display"],
                "stated_span": markers["stated_span"],
                "value": markers["value"],
                "value_json": json.dumps(markers["value_json"]),
                "operation": "absolute",
                "source_key": "grid-src-" + assertion_id,
                "namespace": self.ns,
                "group_id": self.ns,
            },
        )
        for prop in ("stated_span", "value", "value_json", "subject_display"):
            self._emit(
                "TypedAssertion", "", prop, "assertion", markers[prop], ("TypedAssertion",), uuid,
                scenario=scenario,
            )

    # ---------------------------------------------------------------- conflicts

    def _conflict_node(
        self,
        *,
        kept_edge: str,
        cause_edge: str,
        group_id: str,
        kept_marker: str,
        cause_marker: str,
        endpoint_uuids: list[str] | None,
        cause_episodes: list[str],
    ) -> str:
        uuid = str(uuidlib.uuid4())
        props: dict[str, Any] = {
            "uuid": uuid,
            "kept_edge_uuid": kept_edge,
            "cause_edge_uuid": cause_edge,
            "group_id": group_id,
            "namespace": group_id,
            "kept_fact": kept_marker,
            "cause_fact": cause_marker,
            "status": "unresolved",
            "seen_count": 7,
            "reason": "contradiction",
            "cause_source": "user",
            "cause_episode_uuids": list(cause_episodes),
        }
        if endpoint_uuids is not None:
            props["endpoint_uuids"] = list(endpoint_uuids)
        self._node("EdgeInvalidationConflict", props)
        return uuid

    def _plant_conflicts(self) -> None:
        if self.kind == "absent":
            return
        markers = self._text_markers(
            "EdgeInvalidationConflict", "", ("kept_fact", "cause_fact"), "conflict"
        )
        a, b = self._plain_entities()
        if self.kind == "memory":
            edge_props = {
                "uuid": str(uuidlib.uuid4()), "fact": "conflict edge", "episodes": [self.gone],
                "name": "", "group_id": self.ns, "namespace": self.ns,
            }
            edge = self._rel(a, b, "RELATES_TO", edge_props)
            uuid = self._conflict_node(
                kept_edge=edge, cause_edge=str(uuidlib.uuid4()), group_id=self.ns,
                kept_marker=markers["kept_fact"], cause_marker=markers["cause_fact"],
                endpoint_uuids=[self.entity, b], cause_episodes=[self.gone],
            )
            variant = "dropped_edge"
        elif self.kind == "entity":
            edge_props = {
                "uuid": str(uuidlib.uuid4()), "fact": "target incident fact", "episodes": [],
                "name": "", "group_id": self.ns, "namespace": self.ns,
            }
            edge = self._rel(self.entity, b, "RELATES_TO", edge_props)
            uuid = self._conflict_node(
                kept_edge=edge, cause_edge=str(uuidlib.uuid4()), group_id=self.ns,
                kept_marker=markers["kept_fact"], cause_marker=markers["cause_fact"],
                endpoint_uuids=[self.entity], cause_episodes=[],
            )
            variant = "target_endpoint"
        else:
            uuid = self._conflict_node(
                kept_edge=str(uuidlib.uuid4()), cause_edge=str(uuidlib.uuid4()),
                group_id=self.ns, kept_marker=markers["kept_fact"],
                cause_marker=markers["cause_fact"], endpoint_uuids=[self.entity],
                cause_episodes=[self.gone],
            )
            variant = "namespace_record"
        for prop in ("kept_fact", "cause_fact"):
            self._emit(
                "EdgeInvalidationConflict", "", prop, variant, markers[prop],
                ("EdgeInvalidationConflict",), uuid,
            )

    # ---------------------------------------------------------------- merge_audit needle

    def _merge_entry(self, absorbed: str, survivor: str, marker: str) -> str:
        return json.dumps(
            {
                "snapshot_at": "2026-01-01T00:00:00Z",
                "absorbed_uuid": absorbed,
                "survivor_uuid": survivor,
                "similarity": 0.9,
                "properties": {
                    "uuid": absorbed,
                    "name": "absorbed name",
                    "summary": marker,
                    "content": marker,
                    "source": "grid",
                    "source_confidence": 0.5,
                    "sources": [],
                    "corroboration": 0,
                    "type": "PERSON",
                    "scope": "PERSISTENT",
                    "created_at": "2026-01-01T00:00:00Z",
                    "namespace": self.ns,
                },
                "relationships": [],
                "mentioned_by_episodes": [self.gone],
                "survivor_episodes_before": [],
                "retention_sources": [],
                "survivor_retention_sources_before": [],
            },
            ensure_ascii=False,
        )

    def _plant_merge_audit_needle(self) -> None:
        marker = self._mk("Entity", "merge_audit", "merge_audit", "needle")
        survivor = str(uuidlib.uuid4())
        absorbed = self.gone if self.kind == "absent" else self.entity
        self._node(
            "Entity",
            {
                "uuid": survivor,
                "name": "grid merge survivor",
                "group_id": self.ns,
                "namespace": self.ns,
                "type": "PERSON",
                "merge_audit": [self._merge_entry(absorbed, survivor, marker)],
            },
        )
        self._emit(
            "Entity", "merge_audit", "merge_audit", "needle", marker, ("Entity",), survivor
        )

    # ---------------------------------------------------------------- Todo / work artifacts

    def _plant_todo_and_work(self) -> None:
        if not self._main_active:
            return
        todo = str(uuidlib.uuid4())
        todo_markers = self._text_markers("Todo", "", ("content", "code_ref"), "todo")
        self._node(
            "Todo",
            {
                "uuid": todo,
                "content": todo_markers["content"],
                "code_ref": todo_markers["code_ref"],
                "priority": "normal",
                "status": "open",
                "source": "claude-code",
                "namespace": self.ns,
            },
        )
        for prop in ("content", "code_ref"):
            self._emit("Todo", "", prop, "todo", todo_markers[prop], ("Todo",), todo)
        loc = str(uuidlib.uuid4())
        loc_markers = self._text_markers(
            "TodoLocation", "", ("raw_segment", "path", "symbol"), "todo_loc"
        )
        self._node(
            "TodoLocation",
            {
                "uuid": loc,
                "ordinal": 0,
                "raw_segment": loc_markers["raw_segment"],
                "project": "grid",
                "path": loc_markers["path"],
                "kind": "file",
                "symbol": loc_markers["symbol"],
                "resolution_status": "resolved",
                "schema_version": 2,
            },
        )
        self._rel(
            todo, loc, "HAS_LOCATION",
            {"uuid": str(uuidlib.uuid4())},
            source_labels="Todo", target_labels="TodoLocation",
        )
        for prop in ("raw_segment", "path", "symbol"):
            self._emit(
                "TodoLocation", "", prop, "todo_loc", loc_markers[prop], ("TodoLocation",), loc
            )

        artifact = str(uuidlib.uuid4())
        artifact_markers = self._text_markers(
            "WorkArtifact", "", ("title", "status_raw", "status_unresolved_reason"), "artifact"
        )
        self._node(
            "WorkArtifact",
            {
                "uuid": artifact,
                "artifact_uuid": artifact,
                "artifact_type": "PLAN",
                "title": artifact_markers["title"],
                "status": "draft",
                "status_raw": artifact_markers["status_raw"],
                "status_unresolved_reason": artifact_markers["status_unresolved_reason"],
                "namespace": self.ns,
                "schema_version": 1,
            },
        )
        for prop in ("title", "status_raw", "status_unresolved_reason"):
            self._emit(
                "WorkArtifact", "", prop, "artifact", artifact_markers[prop],
                ("WorkArtifact",), artifact,
            )

        source = str(uuidlib.uuid4())
        source_markers = self._text_markers(
            "ArtifactSource", "", ("locator_repository", "locator_path"), "artifact_source"
        )
        self._node(
            "ArtifactSource",
            {
                "uuid": source,
                "source_uuid": source,
                "medium": "file",
                "version": "v1",
                "integrity": None,
                "schema_version": 1,
                "locator_repository": source_markers["locator_repository"],
                "locator_path": source_markers["locator_path"],
            },
        )
        self._rel(
            artifact, source, "EMBODIED_IN",
            {"uuid": str(uuidlib.uuid4())},
            source_labels="WorkArtifact", target_labels="ArtifactSource",
        )
        for prop in ("locator_repository", "locator_path"):
            self._emit(
                "ArtifactSource", "", prop, "artifact_source", source_markers[prop],
                ("ArtifactSource",), source,
            )

        aloc = str(uuidlib.uuid4())
        aloc_markers = self._text_markers(
            "ArtifactLocation", "", ("raw_segment", "path", "symbol"), "artifact_loc"
        )
        self._node(
            "ArtifactLocation",
            {
                "uuid": aloc,
                "ordinal": 0,
                "raw_segment": aloc_markers["raw_segment"],
                "path": aloc_markers["path"],
                "symbol": aloc_markers["symbol"],
                "resolution_status": "resolved",
                "schema_version": 1,
            },
        )
        self._rel(
            artifact, aloc, "HAS_LOCATION",
            {"uuid": str(uuidlib.uuid4())},
            source_labels="WorkArtifact", target_labels="ArtifactLocation",
        )
        for prop in ("raw_segment", "path", "symbol"):
            self._emit(
                "ArtifactLocation", "", prop, "artifact_loc", aloc_markers[prop],
                ("ArtifactLocation",), aloc,
            )

        decl = str(uuidlib.uuid4())
        decl_marker = self._mk("ArtifactDeclaration", "", "raw_target", "artifact_decl")
        self._node(
            "ArtifactDeclaration",
            {
                "uuid": decl,
                "declaration_uuid": decl,
                "key": "grid-decl",
                "kind": "plan",
                "raw_target": decl_marker,
                "ordinal": 0,
                "resolution_status": "unresolved",
                "unresolved_reason": "not_yet_resolved",
                "schema_version": 1,
            },
        )
        self._rel(
            artifact, decl, "DECLARES",
            {"uuid": str(uuidlib.uuid4())},
            source_labels="WorkArtifact", target_labels="ArtifactDeclaration",
        )
        self._emit(
            "ArtifactDeclaration", "", "raw_target", "artifact_decl", decl_marker,
            ("ArtifactDeclaration",), decl,
        )

        question = str(uuidlib.uuid4())
        question_markers = self._text_markers(
            "OpenQuestion", "", ("text", "raw_segment"), "artifact_question"
        )
        self._node(
            "OpenQuestion",
            {
                "uuid": question,
                "question_uuid": question,
                "ordinal": 0,
                "text": question_markers["text"],
                "raw_segment": question_markers["raw_segment"],
                "status": "open",
                "schema_version": 1,
            },
        )
        self._rel(
            artifact, question, "HAS_OPEN_QUESTION",
            {"uuid": str(uuidlib.uuid4())},
            source_labels="WorkArtifact", target_labels="OpenQuestion",
        )
        for prop in ("text", "raw_segment"):
            self._emit(
                "OpenQuestion", "", prop, "artifact_question", question_markers[prop],
                ("OpenQuestion",), question,
            )

    # ---------------------------------------------------------------- stale anchor notes

    def _plant_notes(self) -> None:
        markers = self._text_markers(
            "StaleAnchorVerification", "", ("notes", "path", "basis"), "note"
        )
        uuid = str(uuidlib.uuid4())
        memory_uuid = self.gone if self.kind in ("memory", "absent") else self.entity
        self._node(
            "StaleAnchorVerification",
            {
                "uuid": uuid,
                "memory_uuid": memory_uuid,
                "namespace": self.ns,
                "path": markers["path"],
                "outcome": "still_valid",
                "notes": markers["notes"],
                "basis": markers["basis"],
            },
        )
        for prop in ("notes", "path", "basis"):
            self._emit(
                "StaleAnchorVerification", "", prop, "note", markers[prop],
                ("StaleAnchorVerification",), uuid,
            )

    # ---------------------------------------------------------------- Evidence

    def _plant_evidence(self) -> None:
        markers = self._text_markers("Evidence", "", ("note", "ref"), "evidence")
        uuid = str(uuidlib.uuid4())
        owner: str | None = self.entity
        if self.kind == "absent":
            owner = None  # already gone: the node is a leftover without SUPPORTED_BY
        elif self.kind == "memory":
            # As create_artifact writes it: its own Entity, group_id '' and no namespace.
            owner = str(uuidlib.uuid4())
            self._node(
                "Entity",
                {
                    "uuid": owner,
                    "artifact_id": owner,
                    "name": "grid artifact",
                    "summary": "",
                    "content": "",
                    "group_id": "",
                    "type": "SEMANTIC",
                    "scope": "PERSISTENT",
                    "is_artifact": True,
                    "artifact_type": "decision",
                    "artifact_status": "trusted",
                },
            )
        self._node(
            "Evidence",
            {
                "uuid": uuid,
                "artifact_id": owner or self.entity,
                "kind": "document",
                "ref": markers["ref"],
                "note": markers["note"],
                "directness": 1.0,
                "is_structural": False,
            },
        )
        if owner is not None:
            self._rel(
                owner, uuid, "SUPPORTED_BY",
                {"uuid": str(uuidlib.uuid4())},
                source_labels="Entity", target_labels="Evidence",
            )
        for prop in ("note", "ref"):
            self._emit("Evidence", "", prop, "evidence", markers[prop], ("Evidence",), uuid)

    # ---------------------------------------------------------------- publication intents

    def _plant_publication_intent(self) -> None:
        props = ("expected_name", "source_description")
        markers = self._text_markers("EvidencePublicationIntent", "", props, "intent")
        uuid = str(uuidlib.uuid4())
        self._node(
            "EvidencePublicationIntent",
            {
                "uuid": uuid,
                "intent_key": uuid,
                "operation_id": str(uuidlib.uuid4()),
                "episode_uuid": self.gone,
                "namespace_key": self.ns,
                "group_id": self.ns,
                "generation": 0,
                "status": "PENDING",
                **markers,
            },
        )
        for prop in props:
            self._emit(
                "EvidencePublicationIntent", "", prop, "intent", markers[prop],
                ("EvidencePublicationIntent",), uuid,
            )

    # ---------------------------------------------------------------- old View repair receipts

    def _plant_view_repair(self) -> None:
        """A finished receipt of an earlier erase, written while receipts still stored names."""
        props = (
            "view_key", "predicate", "domain",
            "claimed_view_key", "claimed_predicate", "claimed_domain",
        )
        markers = self._text_markers("ViewProjectionRepair", "", props, "old_receipt")
        uuid = str(uuidlib.uuid4())
        view_uuid = str(uuidlib.uuid4())
        operation_id = str(uuidlib.uuid4())
        self._node(
            "ViewProjectionRepair",
            {
                "uuid": uuid,
                "repair_key": f"{operation_id}\u001f{view_uuid}",
                "operation_id": operation_id,
                "operation_kind": "EVIDENCE_ERASURE",
                "view_uuid": view_uuid,
                "view_kind": "timeline",
                "view_subtype": "",
                "namespace": self.ns,
                "namespace_key": self.ns,
                "subject_uuid": self.entity,
                "source_family": "none",
                "reconstructible": False,
                "status": "terminal_not_rebuildable",
                "terminal_reason": "not_rebuildable",
                **markers,
                "view_key": f"{self.ns}::{markers['view_key']}::timeline",
                "claimed_view_key": f"{self.ns}::{markers['claimed_view_key']}::timeline",
            },
        )
        for prop in props:
            self._emit(
                "ViewProjectionRepair", "", prop, "old_receipt", markers[prop],
                ("ViewProjectionRepair",), uuid,
            )

    # ---------------------------------------------------------------- absent-only graph

    def _plant_absent_main(self) -> None:
        # Raw capture left behind for the absent target (main variant).
        rc = str(uuidlib.uuid4())
        self._rc_main = rc
        rc_markers = self._text_markers(
            "Entity", "raw_capture_for", ("content", "name"), "absent_raw"
        )
        self._node(
            "Entity",
            self._raw_capture_props(rc, rc_markers, self.ns, raw_capture_for=self.gone),
        )
        for prop in ("content", "name"):
            self._emit(
                "Entity", "raw_capture_for", prop, "absent_raw", rc_markers[prop],
                ("Entity",), rc,
            )

        # Variant (a): a View whose view_subject_uuid is the leftover raw capture's uuid.
        view = str(uuidlib.uuid4())
        view_markers = {
            "summary": self._mk("Entity", "", "summary", "raw_capture_subject_view"),
            "content": self._mk("Entity", "", "content", "raw_capture_subject_view"),
            "view_name": self._mk("Entity", "", "view_name", "raw_capture_subject_view"),
            "view_summary": self._mk("Entity", "", "view_summary", "raw_capture_subject_view"),
        }
        self._node(
            "Entity",
            {
                "uuid": view,
                "name": "grid view",
                "summary": view_markers["summary"],
                "content": view_markers["content"],
                "view_name": view_markers["view_name"],
                "view_summary": view_markers["view_summary"],
                "is_view": True,
                "view_kind": "scalar_state",
                "view_current": True,
                "qs_current": True,
                "retired": False,
                "view_subject_uuid": rc,
                "view_subject": "leftover raw capture",
                "episode_uuids": [],
                "group_id": self.ns,
                "namespace": self.ns,
            },
        )
        for prop in ("summary", "content", "view_name", "view_summary"):
            self._emit(
                "Entity", "", prop, "raw_capture_subject_view", view_markers[prop],
                ("Entity",), view,
            )

        # Absorbed-block holder: the absent branch's only Entity-derived scrub surface.
        holder = str(uuidlib.uuid4())
        self._absorbed_entity = holder
        holder_markers = self._text_markers(
            "Entity", "", (
                "summary", "content", "original_content", "compressed_summary_sha256",
                "view_name", "view_summary", "attributes", "content_embedding", "merge_audit",
                "candidate_notes", "candidate_structured", "candidate_projects", "preference_key", "preference_json",
            ), "absorbed",
        )
        holder_vector = _vector_from_marker(holder_markers["content_embedding"], self.dim)
        block = f"{ABSORBED_BLOCK_SEPARATOR}{self.gone}) on 2026-01-01 --- "
        props, _vectors = self._entity_open_props(holder, holder_markers, self.ns)
        props.update(
            {
                "absorbed_from": [self.gone],
                "content": "kept prefix" + block + holder_markers["content"],
                "original_content": "kept prefix" + block
                + holder_markers["original_content"],
                "summary": holder_markers["summary"],
            }
        )
        self._node(
            "Entity", props,
            {"content_embedding": ("grid_content_embedding", holder_vector)},
        )
        for prop in (
            "summary", "content", "original_content", "compressed_summary_sha256", "view_name",
            "view_summary", "attributes", "content_embedding", "merge_audit", "candidate_notes",
            "candidate_structured", "candidate_projects", "preference_key", "preference_json",
        ):
            marker = holder_vector if prop == "content_embedding" else holder_markers[prop]
            kind = "vector" if prop == "content_embedding" else "text"
            self._emit(
                "Entity", "", prop, "absorbed_block", marker, ("Entity",), holder,
                value_kind=kind,
            )

        # Variant (b): foreign-stamped fact edge and conflict on a leftover raw capture.
        rc_f = str(uuidlib.uuid4())
        self._rc_foreign = rc_f
        rc_f_markers = self._text_markers(
            "Entity", "raw_capture_for", ("content", "name"), "absent_foreign_raw"
        )
        self._node(
            "Entity",
            self._raw_capture_props(
                rc_f, rc_f_markers, self.ns, raw_capture_for=self.gone,
                group_id=self.ns,
            ),
        )
        for prop in ("content", "name"):
            self._emit(
                "Entity", "raw_capture_for", prop, "absent_foreign_raw", rc_f_markers[prop],
                ("Entity",), rc_f,
            )
        foreign_entity = self._node(
            "Entity",
            {
                "uuid": str(uuidlib.uuid4()),
                "name": "grid foreign entity",
                "summary": "",
                "group_id": self.other,
                "namespace": self.other,
                "type": "PERSON",
            },
        )
        f_markers = self._text_markers(
            "RELATES_TO", "", ("fact", "fact_embedding", "name", "time_expression"),
            "absent_foreign_edge",
        )
        f_vector = _vector_from_marker(f_markers["fact_embedding"], self.dim)
        f_edge = self._rel(
            rc_f, foreign_entity, "RELATES_TO",
            {
                "uuid": str(uuidlib.uuid4()),
                "fact": f_markers["fact"],
                "name": f_markers["name"],
                "time_expression": f_markers["time_expression"],
                "episodes": [],
                "group_id": self.other,
                "namespace": self.other,
            },
            {"fact_embedding": ("grid_fact_embedding_foreign", f_vector)},
        )
        self._foreign_edge = f_edge
        for prop in ("fact", "fact_embedding", "name", "time_expression"):
            marker = f_vector if prop == "fact_embedding" else f_markers[prop]
            kind = "vector" if prop == "fact_embedding" else "text"
            self._emit(
                "RELATES_TO", "", prop, "absent_foreign_stamped", marker, ("RELATES_TO",),
                f_edge, value_kind=kind, node_kind="relationship",
            )
        c_markers = self._text_markers(
            "EdgeInvalidationConflict", "", ("kept_fact", "cause_fact"),
            "absent_foreign_conflict",
        )
        conflict = self._conflict_node(
            kept_edge=f_edge, cause_edge=str(uuidlib.uuid4()), group_id=self.other,
            kept_marker=c_markers["kept_fact"], cause_marker=c_markers["cause_fact"],
            endpoint_uuids=[self.gone], cause_episodes=[],
        )
        for prop in ("kept_fact", "cause_fact"):
            self._emit(
                "EdgeInvalidationConflict", "", prop, "absent_foreign_stamped",
                c_markers[prop], ("EdgeInvalidationConflict",), conflict,
            )

        # Relates-to: dead and live edges on the absent target's episode list.
        a, b = self._plain_entities()
        dead_markers = self._text_markers(
            "RELATES_TO", "", ("fact", "fact_embedding", "name", "time_expression"),
            "absent_dead",
        )
        dead_vector = _vector_from_marker(dead_markers["fact_embedding"], self.dim)
        dead_edge = self._rel(
            a, b, "RELATES_TO",
            {
                "uuid": str(uuidlib.uuid4()),
                "fact": dead_markers["fact"],
                "name": dead_markers["name"],
                "time_expression": dead_markers["time_expression"],
                "episodes": [self.gone],
                "group_id": self.ns,
                "namespace": self.ns,
            },
            {"fact_embedding": ("grid_fact_embedding_dead", dead_vector)},
        )
        for prop in ("fact", "fact_embedding", "name", "time_expression"):
            marker = dead_vector if prop == "fact_embedding" else dead_markers[prop]
            kind = "vector" if prop == "fact_embedding" else "text"
            self._emit(
                "RELATES_TO", "", prop, "absent_dead", marker, ("RELATES_TO",), dead_edge,
                value_kind=kind, node_kind="relationship",
            )
        live_markers = self._text_markers(
            "RELATES_TO", "", ("fact", "fact_embedding", "name", "time_expression"),
            "absent_live",
        )
        live_vector = _vector_from_marker(live_markers["fact_embedding"], self.dim)
        live_edge = self._rel(
            a, b, "RELATES_TO",
            {
                "uuid": str(uuidlib.uuid4()),
                "fact": live_markers["fact"],
                "name": live_markers["name"],
                "time_expression": live_markers["time_expression"],
                "episodes": [self.gone, self._survivor_episode_node()],
                "group_id": self.ns,
                "namespace": self.ns,
            },
            {"fact_embedding": ("grid_fact_embedding_absent_live", live_vector)},
        )
        for prop in ("fact", "fact_embedding", "name", "time_expression"):
            marker = live_vector if prop == "fact_embedding" else live_markers[prop]
            kind = "vector" if prop == "fact_embedding" else "text"
            self._emit(
                "RELATES_TO", "", prop, "absent_live", marker, ("RELATES_TO",), live_edge,
                value_kind=kind, node_kind="relationship",
            )

        # MENTIONS: an unrelated live edge is kept by the absent branch.
        mention_marker = self._mk("MENTIONS", "", "surfaces", "absent_unrelated")
        mention_edge = self._rel(
            self._survivor_episode_node(), a, "MENTIONS",
            {"uuid": str(uuidlib.uuid4()), "surfaces": [mention_marker], "group_id": self.ns},
            source_labels="Episodic", target_labels="Entity",
        )
        self._emit(
            "MENTIONS", "", "surfaces", "absent_unrelated", mention_marker, ("MENTIONS",),
            mention_edge, node_kind="relationship",
        )

        self._plant_absent_target_episode()
        self._plant_turn_evidence()
        self._plant_merge_audit_needle()
        self._plant_todo_and_work()
        self._plant_notes()
        self._plant_evidence()
        self._plant_publication_intent()
        self._plant_view_repair()

    def _plant_absent_twin(self) -> None:
        """A queue node whose Graphiti episode, the absent target, was erased without it."""
        twin = str(uuidlib.uuid4())
        markers = self._text_markers(
            "Episodic", "", ("content", "source_description", "name", "preference_key", "preference_json"), "absent_twin"
        )
        self._node(
            "Episodic",
            {
                "uuid": twin,
                **markers,
                "preference_json": json.dumps({"grid_marker": markers["preference_json"]}),
                "processing_state": "READY",
                "resolved_episode_uuid": self.gone,
                "namespace": self.ns,
                "group_id": self.ns,
            },
        )
        for prop, marker in markers.items():
            self._emit(
                "Episodic", "", prop, "absent_twin", marker, ("Episodic",), twin,
                scenario="absent_twin",
            )
        self._plant_turn(twin, "turn_via_twin", scenario="absent_twin")
        if not self._main_active:
            # The erased episode's own turn, which nothing in the graph links to any more.
            self._plant_absent_target_episode()
            self._plant_turn(self.gone, "turn", scenario="absent_twin")

    def _plant_absent_target_episode(self) -> None:
        # The absent target is removed by raw Cypher before the erase; plant it only so the
        # ADMITTED_ON turn evidence can link to it before remove_absent_target deletes it.
        self._node(
            "Episodic",
            {
                "uuid": self.gone,
                "name": "grid absent target",
                "content": "",
                "source_description": "",
                "processing_state": "DONE",
                "namespace": self.ns,
                "group_id": self.ns,
            },
        )

    # ---------------------------------------------------------------- run

    def plant(self) -> list[PlantRecord]:
        if self._main_active:
            if self.kind == "absent":
                self._plant_absent_main()
            else:
                self._plant_targets()
                if self.kind == "namespace_after_loss":
                    self._plant_remaining()
                self._plant_raw_capture()
                self._plant_relates_to()
                self._plant_turn_evidence()
                self._plant_conflicts()
                self._plant_merge_audit_needle()
                self._plant_todo_and_work()
                self._plant_notes()
                self._plant_evidence()
                self._plant_publication_intent()
                self._plant_view_repair()
        if self._absent_twin_active:
            self._plant_absent_twin()
        self._plant_assertions()
        return self.records


def plant_graph(
    repo: Any,
    ctx: GridCtx,
    erase_kind: str,
    *,
    scenario: str | None = None,
) -> PlantBatch:
    """Plant every compatible (non-NA) graph holder for ``erase_kind`` together.

    ``scenario`` narrows to one scenario name ("absent", "absent_assertions", "absent_twin"
    or the kind itself) so a caller can build the assertion-free absent run first.  With
    ``scenario=None`` every scenario is planted.  The returned batch exposes the planted
    records and their uuids/box rows; calling it again with another ctx plants an
    unrelated survivor set with distinct markers.
    """
    if erase_kind not in ERASE_KINDS:
        raise ValueError(f"unknown erase kind {erase_kind!r}")
    for name in ("memory_uuid", "entity_uuid"):
        value = getattr(ctx, name)
        if not value or not _CANONICAL_UUID_RE.match(str(value)):
            raise ValueError(
                f"grid ctx {name} must be a canonical uuid, got {value!r}; "
                "merge_audit scrubbing matches canonical uuid needles only"
            )
    planter = _GraphPlanter(repo, ctx, erase_kind, scenario)
    records = planter.plant()
    marked = {record.uuid for record in records}
    unmarked = tuple(uuid for uuid in planter.node_uuids if uuid not in marked)
    return PlantBatch(records, unmarked)


# --------------------------------------------------------------------------- sidecar planters

_SIDECAR_WHEN = "2026-01-01T00:00:00+00:00"


@dataclass(frozen=True)
class _SidecarSeed:
    conn: sqlite3.Connection
    ctx: GridCtx
    erase_kind: str
    variant: str
    marker: str
    subject_uuid: str

    @property
    def namespace(self) -> str:
        return self.ctx.namespace


def _insert_sidecar_row(seed: _SidecarSeed, table: str, **values: Any) -> int:
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    cursor = seed.conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
        tuple(values.values()),
    )
    if cursor.lastrowid is None:
        raise RuntimeError(f"insert into {table} did not return a rowid")
    return int(cursor.lastrowid)


def _sidecar_token() -> str:
    return uuidlib.uuid4().hex[:16]


def _sidecar_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _sidecar_subject_uuid(ctx: GridCtx, erase_kind: str) -> str:
    return ctx.entity_uuid if erase_kind == "entity" else ctx.memory_uuid


def _packed_vector_from_marker(marker: str) -> bytes:
    vector = _vector_from_marker(marker, DEFAULT_VECTOR_DIMENSION)
    return struct.pack(f"<{len(vector)}f", *vector)


def _plant_pending_actions_context(seed: _SidecarSeed) -> int:
    return _insert_sidecar_row(
        seed,
        "pending_actions",
        node_uuid=seed.subject_uuid,
        action=f"grid_context_{_sidecar_token()}",
        context=seed.marker,
        source_uuid=seed.subject_uuid,
        attempts=0,
        failed_at=_SIDECAR_WHEN,
        failure_reason=None,
        created_at=_SIDECAR_WHEN,
    )


def _plant_pending_actions_failure_reason(seed: _SidecarSeed) -> int:
    return _insert_sidecar_row(
        seed,
        "pending_actions",
        node_uuid=seed.subject_uuid,
        action=f"grid_failure_{_sidecar_token()}",
        context=None,
        source_uuid=seed.subject_uuid,
        attempts=1,
        failed_at=_SIDECAR_WHEN,
        failure_reason=seed.marker,
        created_at=_SIDECAR_WHEN,
    )


def _plant_memory_revisions_old_value(seed: _SidecarSeed) -> int:
    return _insert_sidecar_row(
        seed,
        "memory_revisions",
        recorded_at=_SIDECAR_WHEN,
        node_uuid=seed.subject_uuid,
        field="content",
        old_value=seed.marker,
        new_value=None,
        changed_by="ingest",
        episode_uuid=seed.subject_uuid,
    )


def _plant_memory_revisions_new_value(seed: _SidecarSeed) -> int:
    return _insert_sidecar_row(
        seed,
        "memory_revisions",
        recorded_at=_SIDECAR_WHEN,
        node_uuid=seed.subject_uuid,
        field="content",
        old_value=None,
        new_value=seed.marker,
        changed_by="ingest",
        episode_uuid=seed.subject_uuid,
    )


def _plant_lifecycle_actions_notes(seed: _SidecarSeed) -> int:
    return _insert_sidecar_row(
        seed,
        "lifecycle_actions",
        recorded_at=_SIDECAR_WHEN,
        action="compress",
        node_uuid=seed.subject_uuid,
        session_id=None,
        trigger="manual",
        before_freshness="fresh",
        after_freshness="compressed",
        llm_used=0,
        duration_ms=1,
        notes=seed.marker,
    )


def _plant_merge_audit_snapshot_json(seed: _SidecarSeed) -> int:
    absorbed = str(uuidlib.uuid4())
    snapshot = {
        "snapshot_at": _SIDECAR_WHEN,
        "absorbed_uuid": absorbed,
        "survivor_uuid": seed.subject_uuid,
        "similarity": 0.9,
        "properties": {
            "uuid": absorbed,
            "name": seed.marker,
            "namespace": seed.namespace,
        },
        "relationships": [],
        "mentioned_by_episodes": [],
        "survivor_episodes_before": [],
        "retention_sources": [],
        "survivor_retention_sources_before": [],
    }
    return _insert_sidecar_row(
        seed,
        "merge_audit",
        recorded_at=_SIDECAR_WHEN,
        survivor_uuid=seed.subject_uuid,
        absorbed_uuid=absorbed,
        similarity=0.9,
        snapshot_json=_sidecar_json(snapshot),
        survivor_namespace=seed.namespace,
        absorbed_namespace=seed.namespace,
    )


def _insert_mcp_event(
    seed: _SidecarSeed, *, payload_preview: str | None, error: str | None
) -> int:
    return _insert_sidecar_row(
        seed,
        "mcp_events",
        started_at=_SIDECAR_WHEN,
        completed_at=_SIDECAR_WHEN,
        duration_ms=1,
        operation="grid_operation",
        kind="grid_kind",
        success=1,
        error=error,
        input_size=1,
        result_size=1,
        payload_preview=payload_preview,
        namespace=seed.namespace,
        node_uuid=seed.subject_uuid,
        client_name="grid",
        client_id="grid",
        session_id=None,
        tier="grid",
        stage="grid",
    )


def _plant_mcp_events_payload_preview(seed: _SidecarSeed) -> int:
    return _insert_mcp_event(seed, payload_preview=seed.marker, error=None)


def _plant_mcp_events_error(seed: _SidecarSeed) -> int:
    return _insert_mcp_event(seed, payload_preview=None, error=seed.marker)


def _insert_recall_lab_run(seed: _SidecarSeed, **content: Any) -> int:
    values: dict[str, Any] = {
        "recorded_at": _SIDECAR_WHEN,
        "query": "",
        "preset": "knowledge",
        "namespace": seed.namespace,
        "judge_enabled": 1,
        "judge_ok": 1,
        "judge_model": "grid-judge",
        "winner_id": "production",
        "tied_ids_json": "[]",
        "arms_json": "[]",
        "request_json": "{}",
        "result_json": "{}",
    }
    values.update(content)
    return _insert_sidecar_row(seed, "recall_lab_runs", **values)


def _plant_recall_lab_runs_query(seed: _SidecarSeed) -> int:
    return _insert_recall_lab_run(seed, query=seed.marker)


def _plant_recall_lab_runs_arms_json(seed: _SidecarSeed) -> int:
    arms = [{"id": "grid", "label": "grid", "ok": True, "results": [{"content": seed.marker}]}]
    return _insert_recall_lab_run(seed, arms_json=_sidecar_json(arms))


def _plant_recall_lab_runs_request_json(seed: _SidecarSeed) -> int:
    request = {"query": seed.marker, "preset": "knowledge", "judge": True}
    return _insert_recall_lab_run(seed, request_json=_sidecar_json(request))


def _plant_recall_lab_runs_result_json(seed: _SidecarSeed) -> int:
    result = {
        "query": "grid",
        "preset": "knowledge",
        "namespace": seed.namespace,
        "arms": [
            {
                "id": "production",
                "label": "Production",
                "ok": True,
                "results": [{"content": seed.marker}],
            }
        ],
        "judgment": {
            "ok": True,
            "model": "grid-judge",
            "winner_id": "production",
            "tied_ids": [],
        },
    }
    return _insert_recall_lab_run(seed, result_json=_sidecar_json(result))


def _plant_recall_query_log_query(seed: _SidecarSeed) -> int:
    return _insert_sidecar_row(
        seed,
        "recall_query_log",
        token=_sidecar_token(),
        operation="recall",
        created_at=_SIDECAR_WHEN,
        client_id="grid",
        session_id=None,
        namespace=seed.namespace,
        preset="knowledge",
        result_limit=10,
        query=seed.marker,
        query_sha256=hashlib.sha256(seed.marker.encode("utf-8")).hexdigest(),
        result_ids_json="[]",
        result_scores_json="[]",
        source_memory_ids_json="[]",
    )


def _insert_extraction_lab_run(seed: _SidecarSeed, **content: Any) -> int:
    values: dict[str, Any] = {
        "recorded_at": _SIDECAR_WHEN,
        "current_message": "",
        "arms_json": "[]",
        "request_json": "{}",
        "result_json": "{}",
        "namespace": seed.namespace,
    }
    values.update(content)
    return _insert_sidecar_row(seed, "extraction_lab_runs", **values)


def _plant_extraction_lab_runs_current_message(seed: _SidecarSeed) -> int:
    return _insert_extraction_lab_run(seed, current_message=seed.marker)


def _plant_extraction_lab_runs_arms_json(seed: _SidecarSeed) -> int:
    arms = [{"label": "grid", "ok": True, "results": [{"content": seed.marker}]}]
    return _insert_extraction_lab_run(seed, arms_json=_sidecar_json(arms))


def _plant_extraction_lab_runs_request_json(seed: _SidecarSeed) -> int:
    request = {"current_message": seed.marker, "model": "grid-model"}
    return _insert_extraction_lab_run(seed, request_json=_sidecar_json(request))


def _plant_extraction_lab_runs_result_json(seed: _SidecarSeed) -> int:
    result = {
        "current_message": "grid",
        "arms": [{"label": "grid", "ok": True, "results": [{"content": seed.marker}]}],
    }
    return _insert_extraction_lab_run(seed, result_json=_sidecar_json(result))


def _plant_failure_events_details_json(seed: _SidecarSeed) -> int:
    details = {"stage": "enrich", "message": seed.marker}
    return _insert_sidecar_row(
        seed,
        "failure_events",
        recorded_at=_SIDECAR_WHEN,
        operation="enrich",
        episode_uuid=seed.subject_uuid,
        failure_stage="enrich",
        classification="transient",
        retryable=1,
        processing_attempt=1,
        queue_depth=0,
        worker_id="grid",
        error_type="GridError",
        error="",
        details_json=_sidecar_json(details),
    )


def _plant_failure_events_error(seed: _SidecarSeed) -> int:
    return _insert_sidecar_row(
        seed,
        "failure_events",
        recorded_at=_SIDECAR_WHEN,
        operation="enrich",
        episode_uuid=seed.subject_uuid,
        failure_stage="enrich",
        classification="transient",
        retryable=1,
        processing_attempt=1,
        queue_depth=0,
        worker_id="grid",
        error_type="GridError",
        error=seed.marker,
        details_json=None,
    )


def _plant_episode_task_events_details_json(seed: _SidecarSeed) -> int:
    details = {"phase": "extract", "message": seed.marker}
    return _insert_sidecar_row(
        seed,
        "episode_task_events",
        recorded_at=_SIDECAR_WHEN,
        episode_uuid=seed.subject_uuid,
        parent_task=None,
        child_task=None,
        phase="extract",
        kind="grid",
        model="grid-model",
        endpoint="grid-endpoint",
        scheduler_task="grid-task",
        details_json=_sidecar_json(details),
    )


def _plant_lifecycle_events_details_json(seed: _SidecarSeed) -> int:
    details = {"component": "ingest", "note": seed.marker}
    return _insert_sidecar_row(
        seed,
        "lifecycle_events",
        recorded_at=_SIDECAR_WHEN,
        phase="ingest",
        event="grid_event",
        status="ok",
        episode_uuid=seed.subject_uuid,
        details_json=_sidecar_json(details),
    )


def _insert_llm_usage_event(
    seed: _SidecarSeed, *, provider_usage_json: str | None, error: str | None
) -> int:
    return _insert_sidecar_row(
        seed,
        "llm_usage_events",
        call_id=uuidlib.uuid4().hex,
        recorded_at=_SIDECAR_WHEN,
        run_id=None,
        episode_uuid=seed.subject_uuid,
        operation="embed",
        kind="embedding",
        model="grid-model",
        endpoint="grid-endpoint",
        status="ok",
        duration_ms=1,
        input_tokens=1,
        output_tokens=1,
        total_tokens=2,
        cached_input_tokens=0,
        reasoning_output_tokens=0,
        provider_usage_json=provider_usage_json,
        error=error,
        error_code=None,
        cache_write_input_tokens=0,
        service_tier=None,
    )


def _plant_llm_usage_events_provider_usage_json(seed: _SidecarSeed) -> int:
    usage = {
        "prompt_tokens": 1,
        "completion_tokens": 1,
        "total_tokens": 2,
        "grid_marker": seed.marker,
    }
    return _insert_llm_usage_event(
        seed, provider_usage_json=_sidecar_json(usage), error=None
    )


def _plant_llm_usage_events_error(seed: _SidecarSeed) -> int:
    return _insert_llm_usage_event(seed, provider_usage_json=None, error=seed.marker)


def _plant_recall_receipts_reason(seed: _SidecarSeed) -> int:
    # The forward lineage guards scrub any populated reason AFTER INSERT; a legacy row can
    # only be planted with those guards temporarily lifted, then restored unchanged.
    guards = seed.conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
        "AND tbl_name = 'recall_receipts' "
        "AND name IN ('trg_cf165_recall_reason_insert', 'trg_cf165_recall_reason_update')"
    ).fetchall()
    for name, _sql in guards:
        seed.conn.execute(f'DROP TRIGGER "{name}"')
    try:
        return _insert_sidecar_row(
            seed,
            "recall_receipts",
            token=_sidecar_token(),
            operation="recall",
            client_id="grid",
            session_id=seed.subject_uuid,
            created_at=_SIDECAR_WHEN,
            score_label="useful",
            score_value=1.0,
            reason=seed.marker,
            rated_at=_SIDECAR_WHEN,
        )
    finally:
        for _name, sql in guards:
            if sql:
                seed.conn.execute(sql)


def _insert_graph_operation(
    seed: _SidecarSeed, *, before_snapshot_json: str | None, last_error: str | None
) -> int:
    op_id = uuidlib.uuid4().hex
    rowid = _insert_sidecar_row(
        seed,
        "graph_operations",
        op_id=op_id,
        batch_id=None,
        operation_kind="ENTITY_DELETE",
        target_uuid=seed.subject_uuid,
        target_key=None,
        request_json="{}",
        before_snapshot_json=before_snapshot_json,
        expected_after_sha256=None,
        state="COMMITTED",
        attempt_count=0,
        last_error=last_error,
        created_at=_SIDECAR_WHEN,
        updated_at=_SIDECAR_WHEN,
        committed_at=_SIDECAR_WHEN,
    )
    _insert_sidecar_row(
        seed,
        "graph_operation_subjects",
        op_id=op_id,
        subject_uuid=seed.subject_uuid,
    )
    return rowid


def _plant_graph_operations_before_snapshot_json(seed: _SidecarSeed) -> int:
    snapshot = {
        "nodes": {
            seed.subject_uuid: {
                "uuid": seed.subject_uuid,
                "name": seed.marker,
                "relationships": [],
            }
        }
    }
    return _insert_graph_operation(
        seed, before_snapshot_json=_sidecar_json(snapshot), last_error=None
    )


def _plant_graph_operations_last_error(seed: _SidecarSeed) -> int:
    return _insert_graph_operation(seed, before_snapshot_json=None, last_error=seed.marker)


def _graphiti_observation_bytes(seed: _SidecarSeed, response: dict[str, Any]) -> tuple[str, bytes]:
    observation = {
        "schema_id": OBSERVATION_SCHEMA_ID,
        "namespace": seed.namespace,
        "source_episode_uuid": seed.subject_uuid,
        "capture_id": uuidlib.uuid4().hex,
        "chat_attempts": [
            {
                "request_sha256": hashlib.sha256(seed.subject_uuid.encode("utf-8")).hexdigest(),
                "ordinal": 0,
                "outcome": "ok",
                "response": response,
                "prompt_name": "grid",
            }
        ],
        "vectors": [],
        "fulltext_rankings": [],
        "capture": {"add_episode": [], "finalize": []},
        "prompt_fingerprints": {},
        "settings_sha256": "",
    }
    canonical = json.dumps(
        observation,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")
    digest = hashlib.sha256(canonical).hexdigest()
    # Level 0 keeps the JSON bytes literal inside a valid zlib stream so the canary scan sees
    # the marker while the payload remains the real compressed observation shape.
    return digest, zlib.compress(canonical, 0)


def _insert_observation(
    seed: _SidecarSeed, digest: str, payload: bytes
) -> int:
    rowid = _insert_sidecar_row(
        seed,
        "graphiti_observations",
        observation_sha256=digest,
        namespace=seed.namespace,
        queue_uuid=None,
        twin_uuid=None,
        schema_id=OBSERVATION_SCHEMA_ID,
        gate_epoch=0,
        payload=payload,
        created_at=_SIDECAR_WHEN,
    )
    _insert_sidecar_row(
        seed,
        "graphiti_replay_subjects",
        namespace=seed.namespace,
        subject_uuid=seed.subject_uuid,
        observation_sha256=digest,
        role="source",
    )
    return rowid


def _plant_graphiti_observations_payload(seed: _SidecarSeed) -> int:
    digest, payload = _graphiti_observation_bytes(seed, {"grid_marker": seed.marker})
    return _insert_observation(seed, digest, payload)


def _plant_graphiti_replay_vectors_vector(seed: _SidecarSeed) -> int:
    digest, payload = _graphiti_observation_bytes(seed, {"benign": "parent"})
    _insert_observation(seed, digest, payload)
    packed = _packed_vector_from_marker(seed.marker)
    dimensions = len(packed) // 4
    return _insert_sidecar_row(
        seed,
        "graphiti_replay_vectors",
        observation_sha256=digest,
        input_sha256=hashlib.sha256(seed.marker.encode("utf-8")).hexdigest(),
        namespace=seed.namespace,
        model="grid-embed",
        dimensions=dimensions,
        vector=packed,
    )


def _plant_control(seed: _SidecarSeed) -> int:
    return _insert_mcp_event(seed, payload_preview=seed.marker, error=None)


SIDECAR_PLANTERS.update(
    {
        ("pending_actions", "context"): _plant_pending_actions_context,
        ("pending_actions", "failure_reason"): _plant_pending_actions_failure_reason,
        ("memory_revisions", "old_value"): _plant_memory_revisions_old_value,
        ("memory_revisions", "new_value"): _plant_memory_revisions_new_value,
        ("lifecycle_actions", "notes"): _plant_lifecycle_actions_notes,
        ("merge_audit", "snapshot_json"): _plant_merge_audit_snapshot_json,
        ("mcp_events", "payload_preview"): _plant_mcp_events_payload_preview,
        ("mcp_events", "error"): _plant_mcp_events_error,
        ("recall_lab_runs", "query"): _plant_recall_lab_runs_query,
        ("recall_lab_runs", "arms_json"): _plant_recall_lab_runs_arms_json,
        ("recall_lab_runs", "request_json"): _plant_recall_lab_runs_request_json,
        ("recall_lab_runs", "result_json"): _plant_recall_lab_runs_result_json,
        ("recall_query_log", "query"): _plant_recall_query_log_query,
        ("extraction_lab_runs", "current_message"): _plant_extraction_lab_runs_current_message,
        ("extraction_lab_runs", "arms_json"): _plant_extraction_lab_runs_arms_json,
        ("extraction_lab_runs", "request_json"): _plant_extraction_lab_runs_request_json,
        ("extraction_lab_runs", "result_json"): _plant_extraction_lab_runs_result_json,
        ("failure_events", "details_json"): _plant_failure_events_details_json,
        ("failure_events", "error"): _plant_failure_events_error,
        ("episode_task_events", "details_json"): _plant_episode_task_events_details_json,
        ("lifecycle_events", "details_json"): _plant_lifecycle_events_details_json,
        ("llm_usage_events", "provider_usage_json"): (
            _plant_llm_usage_events_provider_usage_json
        ),
        ("llm_usage_events", "error"): _plant_llm_usage_events_error,
        ("recall_receipts", "reason"): _plant_recall_receipts_reason,
        ("graph_operations", "before_snapshot_json"): (
            _plant_graph_operations_before_snapshot_json
        ),
        ("graph_operations", "last_error"): _plant_graph_operations_last_error,
        ("graphiti_observations", "payload"): _plant_graphiti_observations_payload,
        ("graphiti_replay_vectors", "vector"): _plant_graphiti_replay_vectors_vector,
    }
)


def _sidecar_record(
    table: str,
    column: str,
    variant: str,
    erase_kind: str,
    marker: str,
    rowid: int,
    subject_uuid: str,
) -> PlantRecord:
    is_vector = (table, column) == ("graphiti_replay_vectors", "vector")
    value: Any = _packed_vector_from_marker(marker) if is_vector else marker
    return PlantRecord(
        holder=table,
        discriminator="",
        property=column,
        variant=variant,
        scenario=erase_kind,
        marker=value,
        value_kind="vector" if is_vector else "text",
        labels=("sqlite", table),
        uuid=subject_uuid,
        node_kind="row",
        store_kind="sidecar",
        rowid=rowid,
        location=f"{table}:{rowid}:{column}",
    )


def plant_sidecar(db_path: Any, ctx: GridCtx, erase_kind: str) -> PlantBatch:
    """Plant one addressable row per sidecar content column plus one purge control row.

    Keys are the real subject columns for ``erase_kind`` (target/member uuid or namespace),
    so the registry purge addresses each planted row.  Calling this with another ctx plants
    an unrelated survivor set with distinct ids, namespace and markers.
    """
    if erase_kind not in ERASE_KINDS:
        raise ValueError(f"unknown erase kind {erase_kind!r}")
    if not str(ctx.namespace).strip():
        raise ValueError("grid ctx namespace must not be empty")
    subject_uuid = _sidecar_subject_uuid(ctx, erase_kind)
    conn = sqlite3.connect(str(db_path))
    has_tables = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pending_actions'"
    ).fetchone() is not None
    if not has_tables:
        conn.close()
        ensure_sidecar_tables(db_path)
        conn = sqlite3.connect(str(db_path))
    records: list[PlantRecord] = []
    try:
        for table, _discriminator, column in SIDECAR_BOX_ROWS:
            marker = _new_marker()
            planter = SIDECAR_PLANTERS[(table, column)]
            rowid = planter(
                _SidecarSeed(conn, ctx, erase_kind, "target", marker, subject_uuid)
            )
            records.append(
                _sidecar_record(
                    table, column, "target", erase_kind, marker, rowid, subject_uuid
                )
            )
        control_marker = _new_marker()
        control_rowid = _plant_control(
            _SidecarSeed(conn, ctx, erase_kind, "control", control_marker, subject_uuid)
        )
        records.append(
            _sidecar_record(
                "mcp_events",
                "payload_preview",
                "control",
                erase_kind,
                control_marker,
                control_rowid,
                subject_uuid,
            )
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    return PlantBatch(records)


# --------------------------------------------------------------------------- absent prep


def remove_absent_target(repo: Any, ctx: GridCtx) -> None:
    """Raw Cypher prep for erase_kind='absent': remove the target nodes if still present."""
    repo.execute(
        "MATCH (n) WHERE (n:Episodic AND n.uuid = $memory_uuid) "
        "OR (n:Entity AND n.uuid = $entity_uuid) DETACH DELETE n",
        params={"memory_uuid": ctx.memory_uuid, "entity_uuid": ctx.entity_uuid},
    )


def prepare_namespace_after_loss(
    repo: Any, ctx: GridCtx, planted: PlantBatch | None = None
) -> str | None:
    """Raw Cypher prep for erase_kind='namespace_after_loss'.

    Removes the target episode and merges the target Entity into a survivor that keeps the
    merge_audit history record of the absorption, then deletes the absorbed Entity.  The
    namespace erase that follows must clean both the survivor and its history.
    """
    del planted  # the prep operates on ctx's planted target ids
    dialect = dialect_for(repo)
    repo.execute(
        "MATCH (n:Episodic {uuid: $memory_uuid}) DETACH DELETE n",
        params={"memory_uuid": ctx.memory_uuid},
    )
    rows = repo.execute(
        "MATCH (e:Entity {uuid: $entity_uuid}) "
        "RETURN properties(e) AS props, e.namespace AS namespace, e.group_id AS group_id",
        params={"entity_uuid": ctx.entity_uuid},
    )
    if not rows:
        return None
    row = rows[0]
    absorbed = dict(row.get("props") or {})
    namespace = row.get("namespace") or row.get("group_id") or ctx.namespace
    survivor = str(uuidlib.uuid4())
    snapshot_keys = (
        "uuid", "name", "summary", "content", "source", "source_confidence", "sources",
        "corroboration", "type", "scope", "created_at", "namespace",
    )
    snapshot = {key: absorbed.get(key) for key in snapshot_keys}
    snapshot["uuid"] = ctx.entity_uuid
    entry = json.dumps(
        {
            "snapshot_at": "2026-01-01T00:00:00Z",
            "absorbed_uuid": ctx.entity_uuid,
            "survivor_uuid": survivor,
            "similarity": 0.9,
            "properties": snapshot,
            "relationships": [],
            "mentioned_by_episodes": [],
            "survivor_episodes_before": [],
            "retention_sources": [],
            "survivor_retention_sources_before": [],
        },
        ensure_ascii=False,
        default=str,
    )
    copied = {
        key: value
        for key, value in absorbed.items()
        if key not in {
            "uuid", "name", "group_id", "namespace", "merge_audit", "merged_from",
            "content_embedding", "created_at", "name_embedding",
        }
    }
    params: dict[str, Any] = {
        "survivor": survivor,
        "name": str(absorbed.get("name") or "grid merged survivor"),
        "namespace": namespace,
        "entity_uuid": ctx.entity_uuid,
        "entry": entry,
        "props": copied,
        "planted_at": "2026-01-01T00:00:00Z",
    }
    query = (
        "CREATE (s:Entity {uuid: $survivor, name: $name, group_id: $namespace, "
        "namespace: $namespace, merged_from: [$entity_uuid], merge_audit: [$entry], "
        "merge_irreversible: true}) "
        "SET s += $props, s.created_at = "
        + dialect.instant_parameter("planted_at")
    )
    repo.execute(query, params=params)
    _bridge_absorbed_fact_edges(repo, ctx.entity_uuid, survivor, dialect)
    repo.execute(
        "MATCH (e:Entity {uuid: $entity_uuid}) DETACH DELETE e",
        params={"entity_uuid": ctx.entity_uuid},
    )
    return survivor


def _bridge_absorbed_fact_edges(
    repo: Any, absorbed_uuid: str, survivor_uuid: str, dialect: CypherDialect
) -> None:
    """Recreate the absorbed Entity's RELATES_TO edges on the survivor, as a merge does.

    ``merge_entity`` bridges the absorbed node's fact edges onto the survivor with the same
    uuid and properties before deleting the node (correlation_queries_merge.py:407-435);
    every other relationship touching the absorbed Entity or its episode dies with it.
    """
    rows = repo.execute(
        "MATCH (e:Entity {uuid: $absorbed})-[r:RELATES_TO]-(peer:Entity) "
        "RETURN r.uuid AS uuid, properties(r) AS props, peer.uuid AS peer_uuid, "
        "startNode(r).uuid = $absorbed AS outgoing",
        params={"absorbed": absorbed_uuid},
    )
    for row in rows or []:
        props = dict(row.get("props") or {})
        if props.get("uuid") is None or row.get("peer_uuid") is None:
            continue
        vector = props.pop("fact_embedding", None)
        params: dict[str, Any] = {
            "survivor": survivor_uuid,
            "peer": row.get("peer_uuid"),
            "props": props,
        }
        pattern = (
            "(s)-[m:RELATES_TO]->(p)" if row.get("outgoing") else "(p)-[m:RELATES_TO]->(s)"
        )
        statement = (
            "MATCH (s:Entity {uuid: $survivor}), (p:Entity {uuid: $peer}) "
            f"CREATE {pattern} SET m = $props"
        )
        if vector is not None:
            params["fact_embedding"] = list(vector)
            expr = "vecf32($fact_embedding)" if dialect.native else "$fact_embedding"
            statement += f" SET m.fact_embedding = {expr}"
        repo.execute(statement, params=params)


# --------------------------------------------------------------------------- scan / compare


@dataclass(frozen=True)
class BoxScanReport:
    """One box's post-erase scan verdict with the variants and places that held its markers."""

    box: tuple[str, str, str, str]
    outcome_kind: str
    variants: tuple[str, ...]
    places: tuple[str, ...]


@dataclass(frozen=True)
class EraseScanResult:
    """Pure result of comparing planted markers with a whole-graph and whole-sidecar scan."""

    leaks: tuple[BoxScanReport, ...]  # found, but no registered outcome allows it
    lost: tuple[BoxScanReport, ...]  # should have been kept, but is gone
    copies: tuple[BoxScanReport, ...]  # allowed to stay, but also found somewhere else
    stale_gaps: tuple[BoxScanReport, ...]  # a known leak that no longer happens
    unplanted: tuple[BoxScanReport, ...]  # registered variant this run never planted
    undecided: tuple[BoxScanReport, ...]
    found_by_box: Mapping[BoxRow, tuple[str, ...]]
    control_places: tuple[str, ...]
    failure_lines: tuple[str, ...]
    undecided_lines: tuple[str, ...]
    report_lines: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.failure_lines


def _box_label(box: BoxRow) -> str:
    store, holder, discriminator, prop = box
    name = f"{holder}[{discriminator}]" if discriminator else holder
    return f"{store} {name}.{prop}"


def _hit_place(hit: Hit) -> str:
    return f"{hit.store}:{hit.where}:{hit.key}.{hit.prop}"


def _is_planted_place(record: PlantRecord, hit: Hit) -> bool:
    if hit.prop != record.property:
        return False
    if record.store_kind == "sidecar":
        return (hit.store, hit.where, hit.key) == ("sqlite", record.holder, str(record.rowid))
    return (hit.store, hit.key) == (record.node_kind, record.uuid)


def marker_value_matches(value_kind: str, actual: Any, marker: Any) -> bool:
    """Does one stored property/column value hold ``marker`` in the recorded value kind?"""
    if value_kind == "vector":
        if isinstance(marker, (bytes, bytearray, memoryview)):
            return value_matches(actual, bytes(marker))
        if isinstance(actual, (bytes, bytearray, memoryview)):
            return False
        return vector_matches(actual, marker)
    return value_matches(actual, marker)


def planted_marker_hits(
    graph: Sequence[GraphRecord],
    sidecar: Sequence[Mapping[str, Any]],
    marker: Any,
    value_kind: str,
) -> list[Hit]:
    """Every graph property and sidecar column in the whole stores holding one marker."""
    hits: list[Hit] = []
    for record in graph:
        where = ":".join(sorted(record.labels))
        key = str(record.uuid) if record.uuid not in (None, "") else str(record.internal_id)
        for prop, value in record.properties.items():
            if marker_value_matches(value_kind, value, marker):
                hits.append(Hit(record.store, where, key, str(prop)))
    for row in sidecar:
        table = str(row.get("table") or "")
        rowid = "" if row.get("rowid") is None else str(row.get("rowid"))
        values = row.get("values")
        if not isinstance(values, Mapping):
            continue
        for column, value in values.items():
            if marker_value_matches(value_kind, value, marker):
                hits.append(Hit("sqlite", table, rowid, str(column)))
    hits.sort(key=lambda hit: (hit.store, hit.where, hit.key, hit.prop))
    return hits


def planted_location_problem(
    graph: Sequence[GraphRecord],
    sidecar: Sequence[Mapping[str, Any]],
    record: PlantRecord,
) -> str | None:
    """Why ``record`` is not at its exact planted record/property, or None when it is."""
    if record.store_kind == "sidecar":
        wanted_rowid = str(record.rowid)
        row = next(
            (
                item
                for item in sidecar
                if str(item.get("table") or "") == record.holder
                and str(item.get("rowid")) == wanted_rowid
            ),
            None,
        )
        if row is None:
            return (
                f"{_box_label(record.box_row)} variant {record.variant}: sidecar row "
                f"{record.holder}:{record.rowid} was not planted"
            )
        values = row.get("values")
        values = values if isinstance(values, Mapping) else {}
        if record.property not in values:
            return (
                f"{_box_label(record.box_row)} variant {record.variant}: sidecar column "
                f"{record.location} is missing"
            )
        if not marker_value_matches(
            record.value_kind, values[record.property], record.marker
        ):
            return (
                f"{_box_label(record.box_row)} variant {record.variant}: sidecar column "
                f"{record.location} does not hold its marker"
            )
        return None

    expected_store = "relationship" if record.node_kind == "relationship" else "node"
    expected_labels = tuple(sorted(record.labels))
    match = next(
        (
            item
            for item in graph
            if item.store == expected_store
            and item.uuid == record.uuid
            and tuple(sorted(item.labels)) == expected_labels
        ),
        None,
    )
    if match is None:
        return (
            f"{_box_label(record.box_row)} variant {record.variant}: graph "
            f"{expected_store} {record.uuid} ({':'.join(expected_labels)}) was not planted"
        )
    if record.property not in match.properties:
        return (
            f"{_box_label(record.box_row)} variant {record.variant}: graph "
            f"{match.store} {match.uuid} has no planted property {record.property}"
        )
    if not marker_value_matches(
        record.value_kind, match.properties[record.property], record.marker
    ):
        return (
            f"{_box_label(record.box_row)} variant {record.variant}: graph "
            f"{match.store} {match.uuid}.{record.property} does not hold its marker"
        )
    return None


def snapshot_contains_planted(snapshot: Mapping[str, Any], record: PlantRecord) -> bool:
    """Does a ``snapshot`` contain ``record`` and its marker at the planted property/column?"""
    if record.store_kind == "sidecar":
        entry = (snapshot.get("sqlite") or {}).get(f"{record.holder}:{record.rowid}")
        if not isinstance(entry, Mapping):
            return False
        values = entry.get("values")
        if not isinstance(values, Mapping) or record.property not in values:
            return False
        return marker_value_matches(
            record.value_kind, values[record.property], record.marker
        )
    section = "relationships" if record.node_kind == "relationship" else "nodes"
    entry = (snapshot.get(section) or {}).get(str(record.uuid))
    if not isinstance(entry, Mapping):
        return False
    properties = entry.get("properties")
    if not isinstance(properties, Mapping) or record.property not in properties:
        return False
    return marker_value_matches(
        record.value_kind, properties[record.property], record.marker
    )


def survivor_snapshot_keys(
    records: Iterable[PlantRecord],
    sidecar_records: Iterable[Mapping[str, Any]],
) -> tuple[str, ...]:
    """Snapshot keys selecting every planted survivor graph record and sidecar row."""
    sides = {
        (str(row.get("table") or ""), str(row.get("rowid"))): row
        for row in sidecar_records
    }
    keys: list[str] = []

    def add(value: Any) -> None:
        if value is None:
            return
        text = str(value)
        if text and text not in keys:
            keys.append(text)

    for record in records:
        add(record.uuid)
        if isinstance(record.marker, str):
            add(record.marker)
        if record.store_kind != "sidecar":
            continue
        row = sides.get((record.holder, str(record.rowid)))
        values = row.get("values") if isinstance(row, Mapping) else None
        if not isinstance(values, Mapping):
            continue
        if not isinstance(record.marker, str):
            for column in ("observation_sha256", "input_sha256"):
                add(values.get(column))
        else:
            held = any(
                isinstance(value, str) and record.marker in value
                for value in values.values()
            )
            if not held:
                for column in ("observation_sha256", "input_sha256"):
                    add(values.get(column))
    return tuple(sorted(keys))


def _box_report(
    box: BoxRow, outcome: Outcome, variants: Iterable[str], places: Mapping[str, set[str]]
) -> BoxScanReport:
    names = tuple(sorted(variants))
    found_at = {place for name in names for place in places.get(name, ())}
    return BoxScanReport(box, outcome.kind, names, tuple(sorted(found_at)))


def compare_erase_scan(
    planted: Sequence[PlantRecord],
    graph: Sequence[GraphRecord],
    sidecar: Sequence[Mapping[str, Any]],
    outcomes: Mapping[BoxRow, Outcome],
    *,
    control_variant: str = "control",
) -> EraseScanResult:
    """Compare post-erase marker hits with each planted box's registered outcome."""
    places_by_variant: dict[BoxRow, dict[str, set[str]]] = {}
    copies_by_variant: dict[BoxRow, dict[str, set[str]]] = {}  # hits off the planted place
    gone_variants: dict[BoxRow, set[str]] = {}  # variants with a record gone from its place
    control_places: list[str] = []
    for record in planted:
        hits = planted_marker_hits(graph, sidecar, record.marker, record.value_kind)
        box = record.box_row
        elsewhere = {_hit_place(hit) for hit in hits if not _is_planted_place(record, hit)}
        if elsewhere:
            copies_by_variant.setdefault(box, {}).setdefault(record.variant, set()).update(
                elsewhere
            )
        if len(elsewhere) == len({_hit_place(hit) for hit in hits}):
            gone_variants.setdefault(box, set()).add(record.variant)
        if not hits:
            continue
        places_by_variant.setdefault(box, {}).setdefault(record.variant, set()).update(
            _hit_place(hit) for hit in hits
        )
        if record.variant == control_variant:
            control_places.extend(_hit_place(hit) for hit in hits)

    planted_variants: dict[BoxRow, set[str]] = {}
    for record in planted:
        planted_variants.setdefault(record.box_row, set()).add(record.variant)

    leaks: list[BoxScanReport] = []
    lost: list[BoxScanReport] = []
    copies: list[BoxScanReport] = []
    stale_gaps: list[BoxScanReport] = []
    unplanted: list[BoxScanReport] = []
    open_gaps: list[BoxScanReport] = []
    undecided: list[BoxScanReport] = []
    found_by_box: dict[BoxRow, tuple[str, ...]] = {}
    for box in sorted(planted_variants, key=_box_label):
        outcome = outcomes.get(box)
        if outcome is None:
            raise KeyError(f"no registered outcome for planted box {box!r}")
        places = places_by_variant.get(box, {})
        found = set(places)
        if found:
            found_by_box[box] = tuple(sorted(found))

        if isinstance(outcome, Undecided):
            undecided.append(_box_report(box, outcome, found, places))
            continue
        kept_names = set(outcome.kept_variants) if isinstance(outcome, (Kept, Gap)) else set()
        gap_names = set(outcome.gap_variants) if isinstance(outcome, Gap) else set()
        present = planted_variants[box]
        for bucket, names in (
            (leaks, found - kept_names - gap_names),
            (lost, kept_names & gone_variants.get(box, set())),
            (stale_gaps, gap_names & gone_variants.get(box, set())),
            (open_gaps, gap_names & found),
            (unplanted, (kept_names | gap_names) - present),
        ):
            if names:
                bucket.append(_box_report(box, outcome, names, places))
        copied = copies_by_variant.get(box, {})
        if names := set(copied) & (kept_names | gap_names):
            copies.append(_box_report(box, outcome, names, copied))

    failure_lines: list[str] = []
    for item in leaks:
        failure_lines.append(
            f"LEAK {_box_label(item.box)}: expected {item.outcome_kind}, found via "
            f"variant(s) {', '.join(item.variants)} at {'; '.join(item.places)}"
        )
    for item in lost:
        failure_lines.append(
            f"LOST {_box_label(item.box)}: variant(s) {', '.join(item.variants)} should have "
            "been kept but are gone from where they were planted"
        )
    for item in copies:
        failure_lines.append(
            f"COPY {_box_label(item.box)}: variant(s) {', '.join(item.variants)} may stay only "
            f"where they were planted, but are also at {'; '.join(item.places)}"
        )
    for item in stale_gaps:
        failure_lines.append(
            f"STALE {_box_label(item.box)}: known gap via variant(s) "
            f"{', '.join(item.variants)} no longer leaks; remove the gap entry"
        )
    for item in unplanted:
        failure_lines.append(
            f"UNPLANTED {_box_label(item.box)}: {item.outcome_kind} names variant(s) "
            f"{', '.join(item.variants)} that this run never planted"
        )
    if control_places:
        failure_lines.append(
            "CONTROL sidecar row still found at "
            + "; ".join(sorted(set(control_places)))
        )
    undecided_lines = [
        (
            f"UNDECIDED {_box_label(item.box)}: found via variant(s) "
            f"{', '.join(item.variants)} at {'; '.join(item.places)}"
            if item.variants
            else f"UNDECIDED {_box_label(item.box)}: not found"
        )
        for item in undecided
    ]
    gap_lines = [
        f"KNOWN GAP {_box_label(item.box)}: found via variant(s) "
        f"{', '.join(item.variants)} at {'; '.join(item.places)}"
        for item in open_gaps
    ]
    return EraseScanResult(
        leaks=tuple(leaks),
        lost=tuple(lost),
        copies=tuple(copies),
        stale_gaps=tuple(stale_gaps),
        unplanted=tuple(unplanted),
        undecided=tuple(undecided),
        found_by_box=found_by_box,
        control_places=tuple(sorted(set(control_places))),
        failure_lines=tuple(failure_lines),
        undecided_lines=tuple(undecided_lines),
        report_lines=tuple([*failure_lines, *undecided_lines, *gap_lines]),
    )


def survivor_problems(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    *,
    label: str,
    ignore: Mapping[str, str] | Iterable[str] | None = None,
) -> tuple[str, ...]:
    """Named survivor snapshot changes (lost/added/changed complete records)."""
    return tuple(f"{label}: {line}" for line in snapshot_diff(before, after, ignore))


def combine_failure_report(title: str, problems: Sequence[str]) -> str:
    """One failure message listing every collected leftover and survivor problem."""
    return f"{title}:\n" + "\n".join(str(problem) for problem in problems)
