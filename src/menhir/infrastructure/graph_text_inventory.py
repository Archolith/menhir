"""Neo4j text inventory: which (label, property) pairs hold memory text (erasure rebuild R1.1).

The graph counterpart of ``telemetry/erasure_inventory.py`` ``CONTENT_COLUMNS``. An erase must find
every holder of an erased memory's words; the T14 lint
(``tests/test_erasure_text_writer_lint.py``) fails a writer of an inventoried pair that does not
go through a fence. Plan: ``.agent/plans/menhir-erasure-audit-remediation-plan-2026-11-11.md`` R1.1
and plan v2 section 3.4.

``Entity`` text is open-ended (Graphiti custom attributes, View fields), so it is inverted: every
Entity property NOT in :data:`ENTITY_STRUCTURAL_PROPERTIES` counts as text. A new property is text
until someone argues otherwise in that allowlist.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from typing import Any
from uuid import UUID


class HolderSelector(str, Enum):
    """How an erase finds the holders of one memory's text."""

    UUID = "uuid"  # the node is in the erase closure by its own uuid / turn_id
    CLOSURE = "closure"  # reached through the seal closure (queue node, twins, projections)
    PROVENANCE_EDGE = "provenance_edge"  # MENTIONS / RETENTION_SOURCE from an erased episode
    EPISODES_LIST = "episodes_list"  # the item's own ``episodes`` provenance list
    EDGE_UUID_REF = "edge_uuid_ref"  # references a deleted or flagged edge by uuid
    PROVENANCE_LIST = "provenance_list"  # a uuid list property such as absorbed_from / endpoint_uuids
    SOURCE_UUID = "source_uuid"  # a scalar back-reference such as ``raw_capture_for``
    NEEDLE = "needle"  # no structural link; found by an exact uuid needle in serialized text
    UNCLASSIFIED = "unclassified"  # holder selection not designed yet (see ``finding``)


class EraseAction(str, Enum):
    DELETE = "delete"
    DELETE_OR_TOMBSTONE = "delete_or_tombstone"
    SOLE_SOURCE_DELETE_ELSE_SCRUB = "sole_source_delete_else_scrub_and_flag"
    DEAD_DELETE_LIVE_SCRUB = "dead_delete_live_scrub_and_flag"
    DELETE_WITH_OP = "delete_with_op"
    SCRUB = "scrub"


@dataclass(frozen=True)
class TextHolder:
    """One label or relationship type whose properties carry memory text."""

    name: str  # node label or relationship type
    kind: str  # "node" | "relationship"
    text_properties: tuple[str, ...]
    selectors: tuple[HolderSelector, ...]
    action: EraseAction
    #: Remediation finding that still has to close a gap for this holder (R2 / P5), or "".
    finding: str = ""
    #: True when ``text_properties`` is not exhaustive: every non-structural property is text.
    open_ended: bool = False
    #: Restrict the entry to nodes carrying this marker property (e.g. raw captures).
    discriminator: str = ""


#: CF-332: header of a block that conflict resolution appends to a kept entity's content when it
#: absorbs another memory; followed by ``<uuid>) on <date> ---``. The erase cuts these blocks.
ABSORBED_BLOCK_SEPARATOR = "\n\n--- Absorbed from superseded memory ("


def _has_absorbed_block(text: str, uuid: str) -> bool:
    return f"{ABSORBED_BLOCK_SEPARATOR}{uuid})" in text


def _absorbed_block_sources(text: str) -> list[str]:
    """Uuids heading the absorbed blocks of ``text``. Anything else after the separator is a
    memory's own words and must not reach a structural property."""
    sources = []
    for part in text.split(ABSORBED_BLOCK_SEPARATOR)[1:]:
        head = part.split(")", 1)[0]
        try:
            if str(UUID(head)) == head:
                sources.append(head)
        except ValueError:
            continue
    return sources


def _absorbed_carriers(row: dict[str, Any]) -> dict[str, list[str]]:
    """Every memory whose text ``row`` took in, with the uuids whose block holds that text."""
    carriers: dict[str, list[str]] = {}
    for source in [
        *(str(u) for u in row.get("absorbed_from") or []),
        *_absorbed_block_sources(str(row.get("content") or "")),
        *_absorbed_block_sources(str(row.get("original_content") or "")),
    ]:
        carriers[source] = [source]
    for link in row.get("absorbed_via") or []:
        source, _, carrier = str(link).partition(">")
        if carrier not in carriers.setdefault(source, []):
            carriers[source].append(carrier)
    return carriers


def absorbed_via_links(
    keep_uuid: str, keep: dict[str, Any], target_uuid: str, target: dict[str, Any]
) -> list[str]:
    """New ``absorbed_via`` entries for ``keep`` when it takes in ``target``'s content (#902).

    An entry is ``<source>><carrier>``: erasing ``source`` must also cut ``carrier``'s block. The
    carrier is the source itself while its own block is still in the text being merged, and the
    target once the target's text was rewritten over it. ``keep`` is the carrier when it had
    already taken the source in and was rewritten since: no block marks that text, so the erase
    blanks it. ``keep`` can itself be a source (a merged-away memory that came back): the link is
    kept for the next memory that takes ``keep`` in. Rows are the locked reads, before the target's
    block is appended.
    """
    content = str(target.get("content") or "")
    keep_content = str(keep.get("content") or "")
    known = _absorbed_carriers(keep)
    taken = _absorbed_carriers(target)
    links = [
        f"{source}>{carrier if _has_absorbed_block(content, carrier) else target_uuid}"
        for source, carriers in taken.items()
        for carrier in carriers
    ]
    links += [
        f"{source}>{keep_uuid}"
        for source in [target_uuid, *taken]
        if source in known
        and not any(_has_absorbed_block(keep_content, c) for c in known[source])
    ]
    present = set(keep.get("absorbed_via") or [])
    return [
        link for link in dict.fromkeys(links)
        if link not in present and link != f"{keep_uuid}>{keep_uuid}"
    ]


#: Entity properties that never hold memory text. Everything else on an Entity is text.
#: Each group says why it is structural; a property belongs here only with that argument.
ENTITY_STRUCTURAL_PROPERTIES: frozenset[str] = frozenset(
    {
        # Identity and tenancy. ``name`` is the shared identity key that dedupe matches on;
        # a sole-source entity is deleted with its memory, a shared one keeps its name.
        "uuid", "name", "name_embedding", "group_id", "namespace", "labels",
        # Timestamps and lifecycle bookkeeping.
        "created_at", "updated_at", "valid_at", "expired_at", "invalid_at", "last_accessed",
        "last_seen_at", "first_seen_at", "promoted_at", "closed_at", "recorded_at",
        "decay_last_selected_at", "freshness", "sharpness", "hot_count", "rehydration_count",
        "seen_count", "rank", "priority", "enrichment_priority",
        # Classification flags and enums.
        "scope", "source", "source_confidence", "source_kind", "source_client", "user_flagged",
        "bootstrap_scope", "entity_role", "is_self", "is_structural", "identity_source",
        "category", "type", "status", "medium", "role", "declarant", "directness", "retired",
        "retired_reason", "superseded", "pending_review", "enabled", "entity_kind",
        # Memory retire state (retire_memory): a flag, timestamps and the client name. The
        # operator's free-text ``memory_retired_reason`` is text and is NOT here.
        "memory_retired", "memory_retired_at", "memory_restored_at", "memory_retired_by",
        # Erasure and rederive state (uuids, epochs, flags).
        "rederive_pending", "rederive_reason", "rederive_flagged_at", "created_epoch",
        "erasure_scrubbed_epoch", "raw_capture", "raw_capture_for", "absorbed_from",
        "absorbed_via", "merged_from", "merge_irreversible",
        # Entity split bookkeeping: which original a split node came from (`split_from`), the op
        # id of each split (`split_by_op`), and the audit list of one entry per split (an op id,
        # a new uuid, an instant and three counts; never summary or content text).
        "split_from", "split_by_op", "split_audit",
        # Write-lock tokens: a boolean set and removed in the same statement (#431), never stored.
        "_candidate_review_lock", "_artifact_supersede_lock", "_conflict_group_lock",
        "_merge_lock", "_correlation_lock", "_decay_compress_lock",
        "_decay_delete_lock", "_bridge_lock", "_conflict_resolve_lock",
        # Candidate approval state machine (E3c-1): enum, uuids, epoch, tier enum, ISO instant,
        # a short error code and an attempt count. No user text.
        "approval_state", "approval_token", "approval_subject_uuid", "approval_erasure_epoch",
        "approval_tier", "approval_started_at", "approval_error", "approval_attempts",
        "approval_episode_uuid", "approval_episode_uuids", "approval_reject_token",
        "approval_reject_started_at", "approval_checked_at",
        # Conflict and supersession links (uuids and enums).
        "conflict_group_id", "conflict_status", "conflict_created_at", "conflict_confirmed_at",
        "conflict_pending_since",
        "supersedes",
        "superseded_by", "resolution_status", "resolution_reason",
        # Code-structure graph (paths, symbols, commits: repository metadata, not memory).
        "structure_project_id", "structure_project", "structure_role", "structure_path",
        "symbol_signature", "symbol_parent", "symbol_line", "symbol_kind", "symbol_decorator",
        "file_mtime", "repository", "indexed_repository", "indexed_commit", "indexed_dirty",
        "locator_path", "locator_repository", "current_locator_key", "project_id", "code_ref",
        "document_type", "digest",
        # Views: keys, versions, fences. view_name / view_summary are text and are NOT here.
        "view_kind", "view_key", "view_class", "view_current", "qs_current", "qs_key",
        "ss_view_key_current", "view_fence_generation", "evidence_generation", "version",
        "version_kind", "schema_version", "scalar_basis", "supporting_event_count",
        "episode_uuids", "subject_uuid", "subject_uuids",
        # Counting-lane decisions (ids and enums).
        "count_status", "count_decided_at", "count_vote", "count_target_id", "count_run_id",
        "count_reason", "count_attempts",
        # Embedding bookkeeping (the vector of a text field is scrubbed with that field).
        "content_embedding_model", "content_embedding_at",
        # Node kinds and tiers that recall and the cascade filter on (R2: the CF-330 scrub
        # removes every non-structural key, so a missing flag here would be deleted).
        "is_view", "is_quantstate", "is_artifact", "is_verifier", "is_evidence_projection",
        "self_tier", "effective_tier", "importance", "needs_review", "review_flagged_at",
        "ttl_expires", "target_date", "session_id", "user_id", "_menhir_schema_v",
        "belief_branch", "belief_commit", "edge_count", "corroboration", "sources",
        "last_merge_op_id", "erased_at", "erasure_compensation_pending", "dirty_at",
        "structure_dirty", "last_event_after_hash", "last_event_mtime", "last_event_op",
        "last_event_source_client", "smoke_project",
        # Evidence projections, scalar views and quantstate bookkeeping (ids, ranks, enums).
        "evidence_finalized", "evidence_finalized_at", "evidence_quarantined",
        "evidence_quarantine_reason", "evidence_tier", "evidence_rank", "evidence_type",
        "evidence_projection_of", "view_subtype", "view_uuid", "view_subject_uuid", "ss_kind",
        "ss_attribute", "ss_scope", "ss_unit", "qs_counter",
        # Artifacts and candidates: ids, paths, enums and counters (labels and notes are text).
        "artifact_id", "artifact_type", "artifact_status", "artifact_source", "artifact_anchors",
        "candidate_kind", "candidate_type", "candidate_first_seen", "candidate_last_seen",
        "candidate_distinct_sessions", "candidate_evidence_strength",
        # Verifiers: probed env/settings values, never memory text (registry EXEMPT reason).
        "verifier_key", "verifier_kind", "verifier_params", "register_subject",
        "register_counter", "last_probe_at", "last_probe_status", "last_verified_at",
        "last_value", "last_display",
        # Structure-graph project bookkeeping.
        "files_discovered", "files_eligible", "files_indexed", "partial_index",
        "files_symbols_truncated", "files_unfollowed_imports", "function_folders", "name_uses", "name_uses_partial",
        "filled_folders", "folders_without_functions", "fill_first", "fill_stopped", "fill_stopped_at",
        "scan_fingerprint", "scan_narrative_marker", "scanner_schema", "symbols_truncated",
        # Episode processing fields the cascade tombstone writes.
        "processing_state", "processing_stage", "processing_substage",
        "processing_substage_started_at", "processing_progress", "processing_error",
        "processing_heartbeat_at", "processing_completed_at",
    }
)

#: The memory text an Entity can hold today that the structural allowlist does not cover, named
#: for documentation and tests; the authoritative rule is "not in ENTITY_STRUCTURAL_PROPERTIES".
ENTITY_KNOWN_TEXT_PROPERTIES: tuple[str, ...] = (
    "summary", "content", "original_content", "compressed_summary_sha256", "view_name",
    "view_summary", "attributes", "content_embedding", "merge_audit", "candidate_notes",
    "candidate_structured", "candidate_projects", "preference_json", "preference_key",
)

GRAPH_TEXT_INVENTORY: tuple[TextHolder, ...] = (
    TextHolder(
        "Episodic", "node", ("content", "source_description", "name", "preference_json", "preference_key"),
        (HolderSelector.UUID, HolderSelector.CLOSURE), EraseAction.DELETE_OR_TOMBSTONE,
    ),
    TextHolder(
        "Entity", "node", ENTITY_KNOWN_TEXT_PROPERTIES,
        (HolderSelector.PROVENANCE_EDGE, HolderSelector.PROVENANCE_LIST),
        EraseAction.SOLE_SOURCE_DELETE_ELSE_SCRUB,
        open_ended=True,
    ),
    TextHolder(
        "Entity", "node", ("content", "name"), (HolderSelector.SOURCE_UUID,),
        EraseAction.DELETE,
        discriminator="raw_capture_for",
    ),
    TextHolder(
        "RELATES_TO", "relationship",
        # Of the anchored-time props only time_expression quotes the memory; the rest are enums,
        # timestamps, an edge uuid (time_anchor_ref) and a schema/model tag (time_contract).
        # ended_by_reason / ended_by_episode / ended_by_edge (E2c) are an enum and two uuids, not
        # text; erasure removes them from a survivor that names an erased episode or deleted edge
        # (memory_queries._derived_edge_body, namespace_rebuild_erase.EDGE_CYPHER).
        ("fact", "fact_embedding", "name", "time_expression"),
        (HolderSelector.EPISODES_LIST,), EraseAction.DEAD_DELETE_LIVE_SCRUB,
    ),
    TextHolder(
        "TurnEvidence", "node", ("text",), (HolderSelector.UUID, HolderSelector.CLOSURE),
        EraseAction.DELETE,
    ),
    TextHolder(
        "TypedAssertion", "node", ("stated_span", "value", "value_json", "subject_display"),
        (HolderSelector.SOURCE_UUID,), EraseAction.DELETE,
    ),
    TextHolder(
        "EdgeInvalidationConflict", "node", ("kept_fact", "cause_fact"),
        # Found by its edge uuid refs (kept/cause edge; cause may never have persisted, CF-331),
        # or as a provenance list: cause_episode_uuids (the erased cause episode), and
        # endpoint_uuids (every entity endpoint of the kept and cause facts, #895, found when an
        # endpoint Entity is erased even if the cause edge was never saved).
        (HolderSelector.EDGE_UUID_REF, HolderSelector.PROVENANCE_LIST), EraseAction.DELETE_WITH_OP,
    ),
    TextHolder(
        "Entity", "node", ("merge_audit",), (HolderSelector.NEEDLE,), EraseAction.SCRUB,
        discriminator="merge_audit",
    ),
    TextHolder(
        "MENTIONS", "relationship", ("surfaces",),
        (HolderSelector.PROVENANCE_EDGE,), EraseAction.DELETE,
    ),
    # Owned todo and work-artifact records: the namespace erase reaches them through the seal
    # closure (memory_queries_core.NAMESPACE_SUBORDINATES_CALL) and deletes them with their owner.
    # Only the free-text and path properties are listed; ids, states and timestamps are not text.
    TextHolder(
        "Todo", "node", ("content", "code_ref"),
        (HolderSelector.CLOSURE,), EraseAction.DELETE,
    ),
    TextHolder(
        # raw_segment is the author's verbatim segment (prose when it is not a path), path and
        # symbol come from normalizing it (domain.todo_location.ParsedLocation.as_properties).
        "TodoLocation", "node", ("raw_segment", "path", "symbol"),
        (HolderSelector.CLOSURE,), EraseAction.DELETE,
    ),
    TextHolder(
        "WorkArtifact", "node", ("title", "status_raw", "status_unresolved_reason"),
        (HolderSelector.CLOSURE,), EraseAction.DELETE,
    ),
    TextHolder(
        # The locator legs (domain.work_artifact.ArtifactSourceSpec.as_properties); medium,
        # version, integrity and the observation hashes/counts are identifiers and states.
        "ArtifactSource", "node", ("locator_repository", "locator_path"),
        (HolderSelector.CLOSURE,), EraseAction.DELETE,
    ),
    TextHolder(
        "ArtifactLocation", "node", ("raw_segment", "path", "symbol"),
        (HolderSelector.CLOSURE,), EraseAction.DELETE,
    ),
    TextHolder(
        # raw_target keeps the author's frontmatter text verbatim (domain.work_artifact.
        # DeclaredReference); key is a fixed declaration key and the rest are states/ids/times.
        "ArtifactDeclaration", "node", ("raw_target",),
        (HolderSelector.CLOSURE,), EraseAction.DELETE,
    ),
    TextHolder(
        "OpenQuestion", "node", ("text", "raw_segment"),
        (HolderSelector.CLOSURE,), EraseAction.DELETE,
    ),
    TextHolder(
        # The receipt's caller text (operator notes, the reviewed path and the stated basis);
        # the rest are ids, enums, timestamps and hashes.
        "StaleAnchorVerification", "node", ("notes", "path", "basis"),
        (HolderSelector.SOURCE_UUID, HolderSelector.CLOSURE), EraseAction.DELETE,
    ),
    TextHolder(
        # Evidence attached to an artifact by SUPPORTED_BY: the caller's note and reference text;
        # the rest are ids, enums and timestamps.
        "Evidence", "node", ("note", "ref"),
        (HolderSelector.CLOSURE,), EraseAction.DELETE,
    ),
    TextHolder(
        # The episode's name and claimed source. Only a namespace erase reaches it.
        "EvidencePublicationIntent", "node", ("expected_name", "source_description"),
        (HolderSelector.CLOSURE,), EraseAction.DELETE, finding="#895",
    ),
    TextHolder(
        # A non-scalar View key embeds the subject's text, and predicate/domain came from timeline
        # Views. Erase writers store NULL for those kinds; receipts written before that are
        # cleared at every normal start (view_erase_cleanup.clear_old_receipts). Of the erases,
        # only a namespace erase reaches them.
        "ViewProjectionRepair", "node",
        (
            "view_key", "predicate", "domain",
            "claimed_view_key", "claimed_predicate", "claimed_domain",
        ),
        (HolderSelector.CLOSURE,), EraseAction.DELETE,
    ),
)


#: Record types Menhir writes whose properties carry no memory text. Each reason names the
#: properties actually written at every site: ids, enums, counts, timestamps and hashes, or
#: code-structure and repository metadata read from files on disk.
#: A type that holds text belongs in :data:`GRAPH_TEXT_INVENTORY` instead, never in both.
NO_TEXT_RECORD_TYPES: dict[str, str] = {
    # Relationships written with no properties at all.
    "ABOUT": "Written with no properties: a bare link from a question to an entity.",
    "ADMITTED_ON": "Written with no properties: a bare admission link between its endpoints.",
    "ALIAS_OF": "Written with no properties: a bare link from an alias node to its target.",
    "ANSWERS_QUESTION": "Written with no properties: a bare link from an answer to its question.",
    "CONTRIBUTED_TO": "Written with no properties: a bare provenance link between two records.",
    "CREATED_FROM": "Written with no properties: a bare derivation link between two records.",
    "CURRENT_ANCHOR": "Written with no properties: a bare link to the current anchor node.",
    "CURRENT": "Written with no properties: a bare link to the current version node.",
    "DECLARES": "Written with no properties: a bare link from a declaration to its target.",
    "EMBODIED_IN": "Written with no properties: a bare link between a path and its snapshot node.",
    "FOUNDS": "Written with no properties: a bare link from a head node to its version node.",
    "GOVERNS_PUBLICATION": "Written with no properties: a bare link between a fence and its publication.",
    "GROUNDS": "Written with no properties: a bare link between an assertion and its ground.",
    "HAS_ASSERTION": "Written with no properties: a bare link from a node to its assertion.",
    "HAS_LOCATION": "Written with no properties: a bare link from a record to its location node.",
    "HAS_OPEN_QUESTION": "Written with no properties: a bare link from a record to its question.",
    "HAS_REMINDER": "Written with no properties: a bare link from a todo to its reminder node.",
    "HAS_VERSION": "Written with no properties: a bare link from a head node to its version node.",
    "REFERENCES_FILE": "Written with no properties: a bare link to a referenced file node.",
    "REFERENCES_TODO": "Written with no properties: a bare link to a referenced todo node.",
    "SUPERSEDED_ANCHOR": "Written with no properties: a bare link to a superseded anchor node.",
    "SUPERSEDED_BY": "Written with no properties: a bare link to the superseding record.",
    "SUPERSEDES": "Written with no properties: a bare link to the superseded record.",
    "SUPPORTED_BY": "Written with no properties: a bare link from an artifact to its evidence.",
    "INFERRED_VIEW_OF": "Written with only created_at (a timestamp); the link carries no text.",
    "READ_CONTEXT": "Written with created_at (timestamp), inferred (boolean), kind (enum) and position (integer); no text property.",
    "REFERENCES": "Written with only created_at (a timestamp); the link carries no text.",
    "VERIFIED_BY": "Written with only created_at (a timestamp); the link carries no text.",
    # Nodes whose written properties are identifiers, enums, counts, timestamps or hashes.
    "AssertionRebind": "Written with assertion/source/rebind keys, uuids, namespace, merge op id and rebound_at; all ids and timestamps.",
    "ConsolidationWatermark": "Written with group_id and last_run_at only: an id and a timestamp.",
    "CountingConsolidationWatermark": "Written with group id, epoch and incarnation counters, timestamps, lease fields, an owner id and rebuild subject ids; no text property.",
    "ErasureMarker": "Written with namespace key, op id, uuids, epochs, timestamps and boolean flags; no text property.",
    "ErasurePurgeReceipt": "Written with op id, target uuid and integer deleted/flagged counts; no text property.",
    "EvidenceNamespaceFenceDuplicate": "Written with no properties: only the identity key in its MERGE pattern is stored.",
    "EvidenceNamespaceFence": "Written with namespace key, epoch and generation counters, operation ids, lock nonce and timestamps, and erasing attempt counters; no text property.",
    "ProjectionDefinitionState": "Written with definition id, version and epoch counters, timestamps and a semantic hash; no text property.",
    "ScalarConsolidationWatermark": "Written with group id, cursor uuid and timestamp, last_run_at and perceiver_version; ids, a timestamp and a version enum.",
    "ScalarReconcile": "Written with operation/receipt/merge ids, namespace, operation kind and status enums and timestamps; no text property.",
    "TypedAssertionHead": "Written with claim and source keys, subject uuid, namespace, identity version and created_at; identifiers, an enum and timestamps.",
    "TypedReadMarker": "Written with marker key, turn id, perceiver version, rank and timestamps; no text property.",
    "ErasedRetryKey": "Written with record_key (hash), key_type (enum), namespace_key and op_id (ids); no text property.",
    "CountingFlagState": "Written with namespace_key and group_id (silo ids), the enabled and match booleans and updated_at; no text property.",
    "HISTORY_ENTRY": "Written with ordinal (integer), operation (assertion operation enum) and valid_at (timestamp) only.",
    "RETENTION_SOURCE": "Written with the direct boolean, or copied whole from another RETENTION_SOURCE edge; no text property.",
    "ScalarProjectionRepair": "Written with repair/assertion keys, operation ids and kind, namespace, subject uuid, status and timestamps; no text property.",
    "DerivedRederiveRepair": "Written with keys, uuids, counters, status and timestamps; last_error holds an error class name only.",
    "ProjectionWorkState": "Written with ids, epochs, leases and fixed reason codes; target_json holds subject uuid, namespace, attribute, scope and unit names, never a value.",
    "ProjectionDerivationReceipt": "Written with ids, epochs and hashes; target_json holds subject uuid, namespace, attribute, scope and unit names, never a value.",
    "ProjectionPreparationReport": "Written with report ids, counts, timestamps, a machine name and fixed note codes; no text property.",
    # Code structure and repository metadata, read from files on disk rather than from memories.
    "SnapshotEntity": "Code structure: file and symbol names, paths and descriptions read from an uploaded project snapshot.",
    "CanonicalView": "Code structure: project id, snapshot view key, root ids, generation and a degraded reason.",
    "ViewRoot": "Code structure: project id, snapshot view key, snapshot id, state, lease and timestamps.",
    "ANCHORED_TO": "Written with enums, a weight, and a fact that is a fixed phrase plus the linked file's path.",
    "CALLS": "Code structure: evidence and mechanism of a call between two code symbols.",
    "PROOF_USES": "Local proof dependency between symbols with an optional boolean in_statement flag.",
    "CONTAINS_REPO": "Repository metadata: the relative path of a nested repository.",
    "ProjectIdentity": "Repository metadata: project id, root paths, host and bound repository.",
    "Repository": "Repository metadata: repository key and the operator identity that hosts it.",
    "RepositoryAlias": "Repository metadata: repository URLs and paths and the keys derived from them.",
    "StructureNameLock": "Repository metadata: the locked project name.",
    "StructureWriteFence": "Repository metadata: project, writer hosts and roots, generation and a fence reason.",
    "ArtifactReconciliationCursor": "Repository metadata: repository path or URL and a scan position.",
}


def inventoried_pairs() -> frozenset[tuple[str, str]]:
    """Every explicitly listed (label or rel type, property) pair."""
    return frozenset(
        (holder.name, prop) for holder in GRAPH_TEXT_INVENTORY for prop in holder.text_properties
    )


def is_text_property(label: str, prop: str) -> bool:
    """True when writing ``prop`` on a node/relationship of ``label`` writes memory text."""
    if label == "Entity":
        return prop not in ENTITY_STRUCTURAL_PROPERTIES
    return (label, prop) in inventoried_pairs()


def entity_text_properties(props: Iterable[str]) -> set[str]:
    """The text-bearing subset of an Entity's property names."""
    return {p for p in props if p not in ENTITY_STRUCTURAL_PROPERTIES}


def inventoried_labels() -> frozenset[str]:
    return frozenset(holder.name for holder in GRAPH_TEXT_INVENTORY)
