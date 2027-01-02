"""Counter, timeline, metric, and generic View query operations."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from enum import Enum
from typing import Any
from uuid import uuid4

from menhir.domain.namespace import namespace_group_id_error, normalize_namespace, tenant_scope_params
from menhir.domain.recall_visibility import default_recall_visibility_cypher
from menhir.infrastructure.publish_fence import (
    GATE_CYPHER,
    GateFence,
    NewText,
    gate_from_rows,
    read_gate_fence,
)
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.erasure_fence_cypher import row_erasure_gate_cypher
from menhir.infrastructure.scalar_read_guards import scalar_view_erasure_gate

try:  # neo4j is a hard runtime dep; guard the import so unit imports without the driver still load.
    from neo4j.exceptions import ConstraintError as _Neo4jConstraintError
except Exception:  # pragma: no cover - driver always present in the running service
    _Neo4jConstraintError = ()  # type: ignore[assignment]

logger = logging.getLogger(__name__)

#: Placeholder for the supporting-event count inside a kind's `summary_template`. The unchanged-value
#: provenance refresh (plan D2) computes the count INSIDE Cypher (the union must be atomic), so the
#: summary cannot be pre-rendered in Python — it is rendered as a template here and the count is
#: substituted server-side in the same statement that writes the union.
from menhir.infrastructure.view_models import (
    AdmissionAuditKind,
    CounterKind,
    ScalarHistoryKind,
    ScalarStateKind,
    TimelineKind,
    ViewClass,
    ViewKind,
    _COUNT_TOKEN,
    _SHARED_STAMPS,
    _checked_template,
    _counter_retrieval_text,
    _counter_summary,
    _day,
    _fmt,
    _is_older,
    _label_for,
    _log_missing_episodes,
    _normalize_entries,
    _normalize_episode_uuids,
    _now,
    _parse_dt,
    _render_timeline,
    _scalar_norm,
    _timeline_sig,
    _timeline_surface,
)


class _ScalarViewIdentityPreflight(Enum):
    NO_CURRENT = "no_current"
    ONE_CURRENT = "one_current"
    MULTIPLE_CURRENT = "multiple_current"
    UNVERIFIED = "unverified"


class ViewQueryRepositoryMixin:
    def read_gate_fence(self, namespace: str | None) -> GateFence:
        """The erase epoch and open-erase count of ``namespace``'s fence (ADR 0028). Read it
        before loading the text a View will copy, and pass the epoch to that write."""
        from menhir.infrastructure.graph_write_plan import GraphWritePlan

        key = normalize_namespace(namespace)
        if isinstance(self.neo4j, GraphWritePlan):
            # A plan refuses writes after an undeclared read; a declared one is checked again
            # inside the command, so an erase in between rolls the whole commit back.
            return gate_from_rows(self.neo4j.snapshot(
                GATE_CYPHER, {"namespace_key": key}, order_by=("epoch",)))
        return read_gate_fence(self.neo4j, key)

    def _preflight_scalar_view_identity(
        self, *, trusted_namespace: str, candidate_view_keys: tuple[str, ...],
    ) -> _ScalarViewIdentityPreflight:
        """Count owned current scalar-state identities, without selecting one.

        Only migration preflight with a resolved, authorized logical silo and
        exact same-slot keys supplied by the server. This does not build keys,
        authorize a caller, acquire a fence, or prove it is safe to reuse an
        identity. No normal View read or write calls it.
        """
        if (
            not isinstance(trusted_namespace, str)
            or not trusted_namespace
            or namespace_group_id_error(trusted_namespace) is not None
        ):
            raise ValueError("scalar View preflight requires an explicit logical namespace")
        if (
            not isinstance(candidate_view_keys, tuple)
            or not 1 <= len(candidate_view_keys) <= 2
            or any(not isinstance(key, str) or not key or key != key.strip() for key in candidate_view_keys)
            or len(set(candidate_view_keys)) != len(candidate_view_keys)
        ):
            raise ValueError("scalar View preflight requires one or two distinct exact candidate keys")

        # The keys bound the scan, but do not establish ownership. Count every
        # current match before examining the group and stamp, so an uncertain
        # match cannot be reported as an unused slot. The result contains only
        # two counts, never the candidate UUID, key, namespace, or View content.
        rows = self._execute(
            "MATCH (n:Entity {view_kind: 'scalar_state'}) "
            "WHERE n.view_key IN $candidate_view_keys AND coalesce(n.view_current, true) "
            "RETURN count(n) AS current_count, count(CASE WHEN "
            "n.group_id IN $tenant_namespaces "
            "AND (n.namespace IS NULL OR n.namespace IN $tenant_namespaces) "
            "AND n.uuid = toString(n.uuid) AND n.uuid <> '' AND trim(toString(n.uuid)) = n.uuid "
            "AND (n.ss_view_key_current IS NULL OR n.ss_view_key_current = n.view_key) "
            "AND (n.view_class IS NULL OR n.view_class = 'FACT') "
            "AND (n.type IS NULL OR (n.type <> 'STRUCTURE' AND n.type <> 'METRIC')) "
            "AND n.structure_project IS NULL AND n.structure_path IS NULL "
            "AND n.structure_role IS NULL AND NOT coalesce(n.is_evidence_projection, false) "
            "AND NOT ('Metric' IN labels(n)) "
            "THEN 1 END) AS verified_count",
            {"candidate_view_keys": list(candidate_view_keys), **tenant_scope_params(trusted_namespace)},
        )
        outcome = _ScalarViewIdentityPreflight
        if len(rows) != 1 or not isinstance(rows[0], dict):
            return outcome.UNVERIFIED
        current, verified = rows[0].get("current_count"), rows[0].get("verified_count")
        if type(current) is not int or type(verified) is not int or current < 0 or current != verified:
            return outcome.UNVERIFIED
        if current == 0:
            return outcome.NO_CURRENT
        if current == 1:
            return outcome.ONE_CURRENT
        return outcome.MULTIPLE_CURRENT

    def fetch_current(
        self, kind_name: str, *, subject: str, namespace: str, subject_uuid: str | None = None,
        **key_fields: Any,
    ) -> dict[str, Any] | None:
        """Inspect the current View for a registered kind and an explicit namespace."""
        if not isinstance(namespace, str) or not namespace.strip() or namespace_group_id_error(namespace):
            raise ValueError("fetch_current requires a valid explicit namespace")
        kind = self.KINDS[kind_name]
        key = self._kind_key(kind, namespace, subject, key_fields, subject_uuid=subject_uuid)
        return self._fetch_current(kind_name, key)

    def fetch_counter(self, *, subject: str, counter: str, namespace: str | None = None
                      ) -> dict[str, Any] | None:
        return self._fetch_current("counter", self._key(namespace, subject, counter))

    def list_counters(self, *, namespace: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        ns_filter = "AND n.group_id = $ns" if namespace is not None else ""
        # The erase gate runs before ORDER BY and the page limit, so a counter an erase covers
        # cannot take a slot on the page.
        rows = self.neo4j.execute(
            f"MATCH (n:Entity {{view_kind:'counter'}}) WHERE coalesce(n.view_current, true) {ns_filter}"
            f"{scalar_view_erasure_gate('n', 'n')}"
            "RETURN n.view_subject AS subject, n.qs_counter AS counter, n.view_value AS value, "
            "toString(n.valid_at) AS valid_at ORDER BY n.view_value DESC LIMIT $limit",
            {"ns": (namespace or ""), "limit": int(limit)},
        )
        return [dict(r) for r in rows]

    def history(self, *, subject: str, counter: str, namespace: str | None = None
                ) -> list[dict[str, Any]]:
        """Full value history for a counter (current + superseded), newest first."""
        # The erase gate precedes the read so a covered row of the history is never returned.
        rows = self.neo4j.execute(
            "MATCH (n:Entity {view_key:$k}) "
            f"{scalar_view_erasure_gate('n', 'n')}"
            "RETURN n.view_value AS value, coalesce(n.view_current, true) AS current, "
            "toString(n.valid_at) AS valid_at, toString(n.expired_at) AS expired_at "
            "ORDER BY n.valid_at DESC",
            {"k": self._key(namespace, subject, counter)},
        )
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ timeline API

    def record_timeline(
        self, *, subject: str, entries: list[dict[str, Any]], read_epoch: int | NewText,
        namespace: str | None = None,
        source: str = "consolidation", source_confidence: float = 0.6,
        name_embedding: list[float] | None = None,
    ) -> dict[str, Any]:
        """Upsert the chronological View for `subject` from dated `entries`
        (`{when: ISO, what: str, episode_uuid?: str}`). Normalizes once, then records via the
        generic path — same node shape and supersession as a counter; only the value slot differs."""
        norm = _normalize_entries(entries)
        res = self.record(
            "timeline", subject=subject, namespace=namespace, source=source, read_epoch=read_epoch,
            source_confidence=source_confidence, name_embedding=name_embedding, entries=norm,
        )
        res["count"] = int(res.get("view_value") or 0)
        return res

    def fetch_timeline(self, *, subject: str, namespace: str | None = None) -> dict[str, Any] | None:
        """Current timeline View for `subject`: subject, count, parsed entries, valid_at."""
        return self._fetch_current("timeline", self._key(namespace, subject, "timeline"))

    # ------------------------------------------------------------------ Metric API (operator-only)

    def record_metric(
        self, *, subject: str, counter: str, value: float, receipt_op_id: str,
        read_epoch: int | NewText, namespace: str | None = None, valid_at: str | None = None,
        source: str = "instrumentation", source_confidence: float = 0.6,
        audit: dict[str, Any] | None = None, node_uuid: str | None = None,
    ) -> dict[str, Any]:
        """Graph-only Metric write primitive (plan A3/A6).

        NOT called by producers directly -- the MetricWriteCoordinator (step 3) wraps it in the
        saga with a committed receipt. A Metric is a :Metric node, excluded from semantic recall
        by label, carrying type='METRIC' and NO name_embedding or episode provenance.
        `receipt_op_id` ties the node to its immutable metric_receipts row.
        """
        # Identity-stamp contract (plan A3/C2): a Metric with no receipt op id is an unreceipted
        # instrumentation node -- its value cannot be explained and the saga's after-state
        # fingerprint (which stamps metric_last_receipt_op_id) has nothing to point at. Reject it
        # here rather than write a provenance-less node. Defense in depth: the coordinator always
        # supplies a real op id, but record_metric is the graph-only primitive and must self-guard.
        if not (receipt_op_id and str(receipt_op_id).strip()):
            raise ValueError(
                "METRIC writes require a non-empty receipt_op_id (provenance/identity stamp): a "
                "Metric node must reference its immutable metric_receipts row (plan A3/C2)."
            )
        kind = self.KINDS["counter"]
        payload: dict[str, Any] = {"counter": counter, "value": float(value), "valid_at": valid_at}
        key = self._key(namespace, subject, kind.key_discriminator(payload))
        name, summary = kind.surface(subject, payload)
        # type='METRIC' overrides the CREATE's inline 'SEMANTIC' via SET n += $extra; the receipt
        # pointer is provenance-only (not in the signature, so it never triggers supersession).
        props = {
            **kind.write_props(subject, key, payload),
            "type": "METRIC",
            "metric_last_receipt_op_id": receipt_op_id,
        }
        res = self._write_version(
            kind=kind.name, key=key, subject=subject, name=name, summary=summary,
            sig=kind.signature(payload), extra_props=props, audit_props=audit,
            namespace=namespace, valid_at=kind.valid_at(payload) or _now(),
            source=source, source_confidence=source_confidence,
            episode_uuids=[], name_embedding=None, read_epoch=read_epoch,
            require_newer=kind.lww_register, view_class=ViewClass.METRIC,
            node_uuid=node_uuid,
            # Same-value fold -> no new version, but it IS a new receipt: repoint the node at it
            # (plan A4). Omitting this made every unchanged rewrite false-drift into NEEDS_REVIEW.
            refresh_props={"metric_last_receipt_op_id": receipt_op_id},
        )
        res["value"] = float(value)
        res["receipt_op_id"] = receipt_op_id
        return res

    def fetch_metric(self, *, subject: str, counter: str, namespace: str | None = None
                     ) -> dict[str, Any] | None:
        """Current Metric value for (subject, counter). Label-scoped to :Metric."""
        return self._fetch_current(
            "counter", self._key(namespace, subject, counter), view_class=ViewClass.METRIC
        )

    def fetch_metric_state(self, *, view_key: str) -> dict[str, Any] | None:
        """Full PROTECTED state of the current Metric for a key -- the saga's precondition read.

        Unlike fetch_metric (which returns the counter's public projection), this returns
        everything the operation owns and must fingerprint: identity, value, label set, type
        stamp, currentness, and the receipt pointer. Without labels/type here, a fingerprint
        cannot detect a Metric whose label or type was corrupted (plan E3).
        """
        # Cardinality-aware read (plan E, Phase 2). Returns the newest current version AND the
        # total count of current versions for the key. `current_count` is fingerprinted, so a graph
        # holding TWO current versions can never match the expected after-state (which asserts
        # exactly one) -- it routes to NEEDS_REVIEW instead. A bare LIMIT 1 hid that: it silently
        # returned the newest of a duplicate set and the saga read it as clean.
        #
        # The atomic create-and-supersede in _write_version means a crash can no longer PRODUCE two
        # currents; this is defense in depth so any PRE-EXISTING duplicate is caught, not papered
        # over. ORDER BY created_at DESC, uuid DESC keeps the chosen row deterministic.
        rows = self.neo4j.execute(
            "MATCH (n:Metric {view_key:$k}) WHERE coalesce(n.view_current, true) "
            "WITH n ORDER BY n.created_at DESC, n.uuid DESC "
            "WITH collect(n) AS cur "
            "RETURN size(cur) AS current_count, "
            "cur[0].uuid AS uuid, cur[0].view_value AS value, cur[0].type AS type, "
            "labels(cur[0]) AS labels, coalesce(cur[0].view_current, true) AS view_current, "
            "cur[0].metric_last_receipt_op_id AS receipt_op_id",
            {"k": view_key},
        )
        if not rows or int(rows[0].get("current_count") or 0) == 0:
            return None
        return dict(rows[0])

    def metric_history(self, *, subject: str, counter: str, namespace: str | None = None
                       ) -> list[dict[str, Any]]:
        """Full value history for a Metric (current + superseded), newest first."""
        rows = self.neo4j.execute(
            "MATCH (n:Metric {view_key:$k}) "
            "RETURN n.view_value AS value, coalesce(n.view_current, true) AS current, "
            "toString(n.valid_at) AS valid_at, toString(n.expired_at) AS expired_at, "
            "n.metric_last_receipt_op_id AS receipt_op_id "
            "ORDER BY n.valid_at DESC",
            {"k": self._key(namespace, subject, counter)},
        )
        return [dict(r) for r in rows]

    def list_metrics(self, *, namespace: str | None = None, source: str | None = None,
                     current_only: bool = True, limit: int = 100) -> list[dict[str, Any]]:
        """Operator listing of Metric nodes. The ONLY listing that returns Metrics -- the generic
        list_views / list_counters are label-scoped to :Entity, so instrumentation never leaks
        into a fact listing (plan A4)."""
        filters: list[str] = []
        if current_only:
            filters.append("coalesce(n.view_current, true)")
        if namespace is not None:
            filters.append("n.group_id = $ns")
        if source is not None:
            filters.append("n.source = $source")
        where = ("WHERE " + " AND ".join(filters)) if filters else ""
        rows = self.neo4j.execute(
            f"MATCH (n:Metric {{view_kind:'counter'}}) {where} {row_erasure_gate_cypher('n', 'n')}"
            "RETURN n.uuid AS uuid, n.view_subject AS subject, n.qs_counter AS counter, "
            "n.view_value AS value, n.source AS source, toString(n.valid_at) AS valid_at, "
            "n.metric_last_receipt_op_id AS receipt_op_id "
            "ORDER BY n.view_value DESC LIMIT $limit",
            {"ns": (namespace or ""), "source": source, "limit": int(limit)},
        )
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ generic read

    def list_views(self, *, kind: str | None = None, namespace: str | None = None,
                   limit: int = 100, include_operator: bool = False) -> list[dict[str, Any]]:
        """List current FACT Views, newest first.

        The default is safe for recall/bootstrap/context consumers and therefore requires the shared
        FACT/RECALL/current/live-provenance predicate. Operator tooling may opt in explicitly to list
        stamped OPERATOR Views as well; direct getters remain the authoritative inspection surface.
        """
        native = dialect_for(self.neo4j).native
        kind_filter = "AND n.view_kind = $kind" if kind is not None else ""
        ns_filter = "AND n.group_id = $ns" if namespace is not None else ""
        visibility = (
            "n.view_class = 'FACT' "
            "AND n.view_audience IN ['RECALL', 'OPERATOR'] "
            "AND coalesce(n.view_current, n.qs_current, false) "
            "AND NOT coalesce(n.retired, false)"
            if include_operator
            else default_recall_visibility_cypher(
                "n", incoming_evidence="view_evidence" if native else None, native=native
            )
        )
        # FalkorDB cannot compile pattern comprehensions inside WHERE: a native read binds the
        # incoming evidence per View, projects the predicate, and filters on the result.
        head = (
            "MATCH (n:Entity {is_view:true}) "
            "CALL { WITH n OPTIONAL MATCH (e)-[:MENTIONS]->(n) RETURN collect(e) AS view_evidence } "
            f"WITH n, ({visibility}) AS _vis WHERE _vis "
            if native and not include_operator
            else f"MATCH (n:Entity {{is_view:true}}) WHERE {visibility} "
        )
        rows = self.neo4j.execute(
            f"{head}"
            f"{kind_filter} {ns_filter} {scalar_view_erasure_gate('n', 'n')}"
            "RETURN n.uuid AS uuid, n.view_kind AS kind, n.view_subject AS subject, "
            "n.view_value AS value, coalesce(n['view_name'], n.name) AS name, "
            "n.group_id AS namespace, "
            "n.view_class AS view_class, n.view_subtype AS view_subtype, "
            "n.view_audience AS view_audience, "
            "toString(n.valid_at) AS valid_at ORDER BY n.valid_at DESC LIMIT $limit",
            {"kind": kind, "ns": (namespace or ""), "limit": int(limit)},
        )
        return [dict(r) for r in rows]
