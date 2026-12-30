"""Native phase-one schema owner; no Neo4j DDL/introspection emulation."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from typing import Any

from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.schema import (
    _SCHEMA_V,
    EDGE_LABELS,
    GRAPHITI_OWNED_INDEXES,
    PHASE_ONE_REQUIRED_CONSTRAINTS,
    PHASE_ONE_REQUIRED_INDEXES,
    PhaseOneSchemaResult,
    _edge_defaults_queries,
    _node_defaults_queries,
)

logger = logging.getLogger(__name__)

#: How long startup waits for an index or constraint build that reports no progress.
_SCHEMA_STALL_S = 10

# Native indexes are per label, with property-specific kinds rather than Neo4j names.
# Keep coverage checked against the existing phase-one contract so additions fail closed.
INDEXES = {
    "entity_type_idx": ("Entity", ("type",), "RANGE"),
    "entity_scope_idx": ("Entity", ("scope",), "RANGE"),
    "episodic_type_idx": ("Episodic", ("type",), "RANGE"),
    "episodic_scope_idx": ("Episodic", ("scope",), "RANGE"),
    "episodic_processing_state_idx": ("Episodic", ("processing_state",), "RANGE"),
    "episodic_resolved_episode_uuid_idx": ("Episodic", ("resolved_episode_uuid",), "RANGE"),
    "episodic_extraction_skipped_for_idx": ("Episodic", ("extraction_skipped_for",), "RANGE"),
    "entity_bootstrap_scope_idx": ("Entity", ("bootstrap_scope",), "RANGE"),
    "episodic_bootstrap_scope_idx": ("Episodic", ("bootstrap_scope",), "RANGE"),
    "episode_uuid": ("Episodic", ("uuid",), "RANGE"),
    "episode_group_id": ("Episodic", ("group_id",), "RANGE"),
    "episode_content": ("Episodic", ("content", "source", "source_description", "group_id"), "FULLTEXT"),
    "entity_artifact_id_idx": ("Entity", ("artifact_id",), "RANGE"),
    "entity_is_artifact_idx": ("Entity", ("is_artifact",), "RANGE"),
    "entity_artifact_status_idx": ("Entity", ("artifact_status",), "RANGE"),
    "evidence_artifact_id_idx": ("Evidence", ("artifact_id",), "RANGE"),
    "evidence_uuid_idx": ("Evidence", ("uuid",), "RANGE"),
    "entity_view_key_idx": ("Entity", ("view_key",), "RANGE"),
    "entity_qs_key_idx": ("Entity", ("qs_key",), "RANGE"),
    "entity_view_kind_idx": ("Entity", ("view_kind",), "RANGE"),
    "entity_view_current_idx": ("Entity", ("view_current",), "RANGE"),
    "entity_view_subject_uuid_idx": ("Entity", ("view_subject_uuid",), "RANGE"),
    "metric_view_key_idx": ("Metric", ("view_key",), "RANGE"),
    "metric_qs_key_idx": ("Metric", ("qs_key",), "RANGE"),
    "metric_view_kind_idx": ("Metric", ("view_kind",), "RANGE"),
    "metric_view_current_idx": ("Metric", ("view_current",), "RANGE"),
    "metric_source_idx": ("Metric", ("source",), "RANGE"),
    "metric_receipt_op_idx": ("Metric", ("metric_last_receipt_op_id",), "RANGE"),
    "erased_retry_key_record_key_idx": ("ErasedRetryKey", ("record_key",), "RANGE"),
    "erased_retry_key_op_id_idx": ("ErasedRetryKey", ("op_id",), "RANGE"),
    "turn_evidence_turn_id_idx": ("TurnEvidence", ("turn_id",), "RANGE"),
}
UNIQUE_NODES = tuple(
    dict.fromkeys(
        tuple((labels[0], props) for _, _, _, labels, props in PHASE_ONE_REQUIRED_CONSTRAINTS)
        + (
            ("Metric", ("uuid",)),
            ("TurnEvidence", ("turn_key",)),
            ("WorkArtifact", ("artifact_uuid",)),
            ("ArtifactSource", ("source_uuid",)),
            ("ArtifactSource", ("current_locator_key",)),
            ("ArtifactReconciliationCursor", ("repository",)),
        )
    )
)


def _requirements(require_graphiti: bool) -> list[tuple[str, tuple[str, ...], str]]:
    constraint_names = {row[0] for row in PHASE_ONE_REQUIRED_CONSTRAINTS}
    if set(INDEXES) != set(PHASE_ONE_REQUIRED_INDEXES) - constraint_names:
        raise RuntimeError("Falkor phase-one index mapping does not cover the schema contract")
    return [spec for name, spec in INDEXES.items() if require_graphiti or name not in GRAPHITI_OWNED_INDEXES]


def _startup_scalar_indexes() -> list[tuple[str, tuple[str, ...], str]]:
    """Range indexes scalar activation needs on a label that startup already indexes.

    Activation runs while saves are in flight. A new index property on a label that a running save
    creates and matches can make the save lose its links, or crash the embedded server (#1633), so
    these are built before any writer starts. Uniqueness stays with ``activate_scalar_state``.
    """
    startup_labels = {label for label, _, _ in INDEXES.values()} | {label for label, _ in UNIQUE_NODES}
    return [(label, props, "RANGE") for label, props, _ in SCALAR_RULES.values() if label in startup_labels]


def _indexes_ready(rows: list[dict[str, Any]], required: list[tuple[str, tuple[str, ...], str]]) -> bool:
    # Range indexes are created without names, so label, property and kind identify one.
    return all(
        any(
            row.get("entitytype") == "NODE"
            and row.get("label") == label
            and row.get("status") == "OPERATIONAL"
            and all(kind in row.get("types", {}).get(prop, []) for prop in properties)
            for row in rows
        )
        for label, properties, kind in required
    )


def _constraints_ready(rows: list[dict[str, Any]]) -> bool:
    return all(
        any(
            row.get("type") == "UNIQUE"
            and row.get("entitytype") == "NODE"
            and row.get("label") == label
            and set(row.get("properties", [])) == set(properties)
            and row.get("status") == "OPERATIONAL"
            for row in rows
        )
        for label, properties in UNIQUE_NODES
    )


def phase_one_schema_ready(
    repo: FalkorLiteRepository, *, require_graphiti: bool = True, schema_only: bool = False,
) -> bool:
    if not _schema_ready(repo, require_graphiti=require_graphiti):
        return False
    if schema_only:
        return True
    # Reuse the existing version stamp so a failed/partial data backfill is retried on next
    # startup even if all native DDL is already operational. No new schema marker is needed.
    params = {"version": _SCHEMA_V, "edge_labels": list(EDGE_LABELS)}
    return not any(
        repo.execute(query, params, timeout_s=3)
        for query in (
            (
                "MATCH (n) WHERE (n:Entity OR n:Episodic) "
                "AND (n._menhir_schema_v IS NULL OR n._menhir_schema_v < $version) RETURN 1 AS stale LIMIT 1"
            ),
            (
                "MATCH ()-[r]->() WHERE type(r) IN $edge_labels "
                "AND (r._menhir_schema_v IS NULL OR r._menhir_schema_v < $version) RETURN 1 AS stale LIMIT 1"
            ),
            "MATCH (n) WHERE n.conflict_group_id IS NOT NULL AND n.conflict_status IS NULL RETURN 1 AS stale LIMIT 1",
        )
    )


def _schema_ready(repo: FalkorLiteRepository, *, require_graphiti: bool) -> bool:
    required = _requirements(require_graphiti) + _startup_scalar_indexes()
    rows = repo.execute("CALL db.indexes()", timeout_s=3)
    if any("UNDER CONSTRUCTION" in str(row.get("status") or "") for row in rows):
        return False
    return _indexes_ready(rows, required) and _constraints_ready(
        repo.execute("CALL db.constraints()", timeout_s=3)
    )


def _wait_for_schema(repo: FalkorLiteRepository, *, require_graphiti: bool) -> None:
    """Wait as long as the native builds advance; fail on a refused constraint or a stalled build.

    One new property makes FalkorDB rebuild every index of its label, full text included, so the wait
    grows with the store and has no fixed limit; the reported count moves all through it. Writers must not start earlier: a publish that
    overlaps an index build can crash the embedded server. Relationship and full-text index builds
    are waited for too, not only the required node indexes.
    """
    progress: list[tuple[Any, Any, Any]] | None = None
    deadline = time.monotonic() + _SCHEMA_STALL_S
    while not _schema_ready(repo, require_graphiti=require_graphiti):
        constraints = repo.execute("CALL db.constraints()", timeout_s=3)
        if any(row.get("status") == "FAILED" for row in constraints):
            raise RuntimeError("Falkor constraint validation failed; existing data requires repair")
        # An index under construction reports its count ("[Indexing] 64778/80000: UNDER CONSTRUCTION").
        rows = repo.execute("CALL db.indexes()", timeout_s=3) + constraints
        current = [(row.get("label"), row.get("entitytype"), row.get("status")) for row in rows]
        if current != progress:
            if progress is None:
                logger.info("Waiting for FalkorDB to build its indexes; a large store can take minutes")
            progress, deadline = current, time.monotonic() + _SCHEMA_STALL_S
        elif time.monotonic() >= deadline:
            raise RuntimeError("Falkor schema did not become operational before the startup deadline")
        time.sleep(0.02)


def bootstrap_phase_one(
    repo: FalkorLiteRepository, *, require_graphiti: bool = False, schema_only: bool = False,
) -> PhaseOneSchemaResult:
    """Install native requirements; wait for enforcement before changing data defaults."""
    executed = 0
    try:
        required = _requirements(False) + _startup_scalar_indexes()
        indexes = repo.execute("CALL db.indexes()", timeout_s=3)
        graph = repo._get_db().select_graph(repo.database)
        ranges: dict[str, set[str]] = {}
        for label, properties, _kind in required:
            ranges.setdefault(label, set()).update(properties)
        for label, properties in UNIQUE_NODES:
            ranges.setdefault(label, set()).update(properties)
        for label, properties in ranges.items():
            existing = {
                prop
                for row in indexes
                if row.get("label") == label and row.get("entitytype") == "NODE"
                for prop, kinds in row.get("types", {}).items()
                if "RANGE" in kinds
            }
            missing = properties - existing
            if missing:
                graph.create_node_range_index(label, *sorted(missing))
                executed += 1
        constraints = repo.execute("CALL db.constraints()", timeout_s=3)
        for label, properties in UNIQUE_NODES:
            if any(
                row.get("type") == "UNIQUE"
                and row.get("entitytype") == "NODE"
                and row.get("label") == label
                and set(row.get("properties", [])) == set(properties)
                for row in constraints
            ):
                continue
            repo._get_db().client.execute_command(
                "GRAPH.CONSTRAINT",
                "CREATE",
                repo.database,
                "UNIQUE",
                "NODE",
                label,
                "PROPERTIES",
                len(properties),
                *properties,
            )
            executed += 1
        if require_graphiti:
            graphiti_specs = [spec for name, spec in INDEXES.items() if name in GRAPHITI_OWNED_INDEXES]
            current_indexes = repo.execute("CALL db.indexes()", timeout_s=3)
            missing_graphiti = [
                (label, props, kind)
                for label, props, kind in graphiti_specs
                if not any(
                    row.get("entitytype") == "NODE"
                    and row.get("label") == label
                    and all(kind in row.get("types", {}).get(prop, []) for prop in props)
                    for row in current_indexes
                )
            ]
            if missing_graphiti:
                raise RuntimeError(
                    "Graphiti-owned Falkor indexes are absent; run build_indices_and_constraints() "
                    "before bootstrap_phase_one(require_graphiti=True)"
                )
        _wait_for_schema(repo, require_graphiti=require_graphiti)
        if schema_only:
            return PhaseOneSchemaResult(True, executed, [])
        params = {"schema_now": encode_instant(datetime.now(UTC))}
        for query in _node_defaults_queries(now_expression="$schema_now") + _edge_defaults_queries(
            now_expression="$schema_now"
        ):
            # No limit: a stopped backfill is undone, so a large graph would fail every startup.
            repo.execute(query, params)
            executed += 1
    except Exception as exc:  # noqa: BLE001 - bootstrap reports failure to the existing startup gate
        return PhaseOneSchemaResult(False, executed, [str(exc)])
    return PhaseOneSchemaResult(True, executed, [])


SCALAR_RULES = {
    "typed_assertion_key_unique": ("TypedAssertion", ("assertion_key",), "UNIQUE"),
    "typed_assertion_id_unique": ("TypedAssertion", ("assertion_id",), "UNIQUE"),
    "typed_assertion_subject_uuid_idx": ("TypedAssertion", ("subject_uuid",), "RANGE"),
    "typed_assertion_claim_key_idx": ("TypedAssertion", ("claim_key",), "RANGE"),
    "typed_assertion_source_key_idx": ("TypedAssertion", ("source_key",), "RANGE"),
    "typed_assertion_episode_idx": ("TypedAssertion", ("episode_uuid",), "RANGE"),
    "typed_assertion_head_source_key_unique": (
        "TypedAssertionHead",
        ("source_key",),
        "UNIQUE",
    ),
    "typed_assertion_head_claim_key_idx": (
        "TypedAssertionHead",
        ("claim_key",),
        "RANGE",
    ),
    "typed_read_marker_key_unique": ("TypedReadMarker", ("marker_key",), "UNIQUE"),
    "assertion_rebind_key_unique": ("AssertionRebind", ("rebind_key",), "UNIQUE"),
    "assertion_rebind_op_idx": ("AssertionRebind", ("merge_op_id",), "RANGE"),
    "scalar_reconcile_receipt_key_unique": (
        "ScalarReconcile",
        ("receipt_key",),
        "UNIQUE",
    ),
    "scalar_reconcile_op_idx": ("ScalarReconcile", ("operation_id",), "RANGE"),
    "scalar_projection_repair_key_unique": (
        "ScalarProjectionRepair",
        ("repair_key",),
        "UNIQUE",
    ),
    "scalar_projection_repair_pending_idx": (
        "ScalarProjectionRepair",
        ("status", "started_at"),
        "RANGE",
    ),
    "scalar_state_view_current_key_unique": (
        "Entity",
        ("ss_view_key_current",),
        "UNIQUE",
    ),
    "counting_watermark_group_unique": (
        "CountingConsolidationWatermark",
        ("group_id",),
        "UNIQUE",
    ),
    "counting_flag_state_namespace_unique": (
        "CountingFlagState",
        ("namespace_key",),
        "UNIQUE",
    ),
    "typed_assertion_operation_idx": ("TypedAssertion", ("operation",), "RANGE"),
}


def scalar_state_schema_ready(repo: FalkorLiteRepository) -> bool:
    """Require native enforcement of every activation-owned schema rule."""
    indexes = repo.execute("CALL db.indexes()", timeout_s=3)
    constraints = repo.execute("CALL db.constraints()", timeout_s=3)
    return _indexes_ready(
        indexes, [(label, props, "RANGE") for label, props, _ in SCALAR_RULES.values()]
    ) and all(
        any(
            row.get("type") == "UNIQUE"
            and row.get("entitytype") == "NODE"
            and row.get("label") == label
            and set(row.get("properties", [])) == set(props)
            and row.get("status") == "OPERATIONAL"
            for row in constraints
        )
        for label, props, kind in SCALAR_RULES.values()
        if kind == "UNIQUE"
    )


def activate_scalar_state(repo: FalkorLiteRepository) -> dict[str, int]:
    """Called only after the shared fresh-identity gate; native DDL, shared data policy."""
    from menhir.infrastructure.falkor import repair_key_expression
    from menhir.infrastructure.schema import get_scalar_state_activation_queries
    from menhir.infrastructure.schema_ddl import schema_rule_name

    # No silent conversion of durable work from an earlier native identity space.
    # This owner runs before DDL/backfills and accepts only the exact fn1 representation.
    for label, key, subject in (
        ("ScalarProjectionRepair", "repair_key", "r.subject_uuid"),
        ("ScalarReconcile", "receipt_key", None),
    ):
        expected = repair_key_expression(
            "r.operation_id", "r.operation_kind", "r.namespace", subject
        )
        rows = repo.execute(
            f"MATCH (r:{label}) WHERE r.{key} IS NULL OR {expected} IS NULL "
            f"OR r.{key} <> {expected} RETURN count(r) AS incompatible"
        )
        if rows and rows[0]["incompatible"]:
            raise RuntimeError(
                f"Native scalar activation refused incompatible {label} identities; "
                "use an explicit migration or purge_scalar_state_nodes() before activation"
            )

    queries = get_scalar_state_activation_queries()
    names = {schema_rule_name(q) for q in queries if q.startswith("CREATE ")}
    if names != set(SCALAR_RULES) or any(
        not q.startswith(("CREATE ", "DROP ", "MATCH ")) for q in queries
    ):
        raise RuntimeError(
            "Native scalar schema mapping does not cover the activation contract"
        )
    executed = 0
    graph = repo._get_db().select_graph(repo.database)
    indexes = repo.execute("CALL db.indexes()")
    by_label: dict[str, set[str]] = {}
    for label, props, _ in SCALAR_RULES.values():
        by_label.setdefault(label, set()).update(props)
    for label, props in by_label.items():
        existing = {
            p
            for row in indexes
            if row.get("label") == label and row.get("entitytype") == "NODE"
            for p, kinds in row.get("types", {}).items()
            if "RANGE" in kinds
        }
        if props - existing:
            graph.create_node_range_index(label, *sorted(props - existing))
            executed += 1
    constraints = repo.execute("CALL db.constraints()")
    # These exact legacy identities are explicitly retired by the original activation owner.
    for label, props in (
        ("TypedAssertionHead", ("claim_key",)),
        ("ScalarReconcile", ("operation_id",)),
    ):
        if any(
            row.get("type") == "UNIQUE"
            and row.get("entitytype") == "NODE"
            and row.get("label") == label
            and set(row.get("properties", [])) == set(props)
            for row in constraints
        ):
            repo._get_db().client.execute_command(
                "GRAPH.CONSTRAINT",
                "DROP",
                repo.database,
                "UNIQUE",
                "NODE",
                label,
                "PROPERTIES",
                len(props),
                *props,
            )
            executed += 1
    # Includes current-key/text backfills and the existing counting-duplicate cleanup policy.
    for query in queries:
        if query.startswith("MATCH "):
            repo.execute(query)
            executed += 1
    constraints = repo.execute("CALL db.constraints()")
    for label, props, kind in SCALAR_RULES.values():
        if kind != "UNIQUE" or any(
            row.get("type") == "UNIQUE"
            and row.get("entitytype") == "NODE"
            and row.get("label") == label
            and set(row.get("properties", [])) == set(props)
            for row in constraints
        ):
            continue
        repo._get_db().client.execute_command(
            "GRAPH.CONSTRAINT",
            "CREATE",
            repo.database,
            "UNIQUE",
            "NODE",
            label,
            "PROPERTIES",
            len(props),
            *props,
        )
        executed += 1
    deadline = time.monotonic() + 10
    while not scalar_state_schema_ready(repo):
        if any(
            row.get("status") == "FAILED"
            for row in repo.execute("CALL db.constraints()")
        ):
            raise RuntimeError("Native scalar constraints refused existing data")
        if time.monotonic() >= deadline:
            raise RuntimeError(
                "Native scalar schema did not become operational before the deadline"
            )
        time.sleep(0.02)
    return {"queries_executed": executed}


EVIDENCE_LIFECYCLE_UNIQUE_NODES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("EvidenceNamespaceFence", ("namespace_key",)),
    ("EvidencePublicationIntent", ("intent_key",)),
    ("EvidenceTombstone", ("tombstone_key",)),
    ("ViewProjectionRepair", ("repair_key",)),
)

EVIDENCE_LIFECYCLE_RANGE_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ErasureMarker", ("subject_uuid", "op_id")),
)


def evidence_lifecycle_schema_ready(repo: FalkorLiteRepository) -> bool:
    """True when all four evidence-lifecycle UNIQUE constraints and ErasureMarker indexes are OPERATIONAL."""
    indexes = repo.execute("CALL db.indexes()", timeout_s=3)
    constraints = repo.execute("CALL db.constraints()", timeout_s=3)
    markers_ready = _indexes_ready(
        indexes, [(label, props, "RANGE") for label, props in EVIDENCE_LIFECYCLE_RANGE_INDEXES]
    )
    return markers_ready and all(
        any(
            row.get("type") == "UNIQUE"
            and row.get("entitytype") == "NODE"
            and row.get("label") == label
            and set(row.get("properties", [])) == set(props)
            and row.get("status") == "OPERATIONAL"
            for row in constraints
        )
        for label, props in EVIDENCE_LIFECYCLE_UNIQUE_NODES
    )


def ensure_evidence_lifecycle_schema(repo: FalkorLiteRepository) -> dict[str, Any]:
    """Install native evidence-lifecycle UNIQUE constraints and ErasureMarker indexes."""
    if evidence_lifecycle_schema_ready(repo):
        return {"status": "ok", "skipped": True, "merged_fences": [], "failures": []}
    graph = repo._get_db().select_graph(repo.database)
    indexes = repo.execute("CALL db.indexes()", timeout_s=3)
    for label, props in (*EVIDENCE_LIFECYCLE_UNIQUE_NODES, *EVIDENCE_LIFECYCLE_RANGE_INDEXES):
        existing = {
            prop
            for row in indexes
            if row.get("label") == label and row.get("entitytype") == "NODE"
            for prop, kinds in row.get("types", {}).items()
            if "RANGE" in kinds
        }
        missing = set(props) - existing
        if missing:
            graph.create_node_range_index(label, *sorted(missing))
    constraints = repo.execute("CALL db.constraints()", timeout_s=3)
    for label, props in EVIDENCE_LIFECYCLE_UNIQUE_NODES:
        if any(
            row.get("type") == "UNIQUE"
            and row.get("entitytype") == "NODE"
            and row.get("label") == label
            and set(row.get("properties", [])) == set(props)
            for row in constraints
        ):
            continue
        repo._get_db().client.execute_command(
            "GRAPH.CONSTRAINT",
            "CREATE",
            repo.database,
            "UNIQUE",
            "NODE",
            label,
            "PROPERTIES",
            len(props),
            *props,
        )
    deadline = time.monotonic() + 10
    while not evidence_lifecycle_schema_ready(repo):
        if any(
            row.get("status") == "FAILED"
            for row in repo.execute("CALL db.constraints()", timeout_s=3)
        ):
            raise RuntimeError("Native evidence-lifecycle constraints refused existing data")
        if time.monotonic() >= deadline:
            raise RuntimeError("Native evidence-lifecycle schema did not become operational")
        time.sleep(0.02)
    return {"status": "ok", "skipped": False, "merged_fences": [], "failures": []}
