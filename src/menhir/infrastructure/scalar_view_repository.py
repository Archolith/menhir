"""Scalar-state View persistence, authority, and retirement operations."""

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

from menhir.domain.assertion_operations import (
    COUNTING_OCCURRENCE_OPS_CYPHER,
    HISTORY_VALUE_OPS_CYPHER,
    SETS_VALUE_OPS_CYPHER,
    VALUE_CLAIM_OPS_CYPHER,
)
from menhir.domain.namespace import (
    TenancyScheme,
    memory_scope_projection_cypher,
    optional_recall_namespace,
    projected_memory_scope,
    same_memory_scope_cypher,
    same_memory_scope_params,
    tenant_scope_cypher,
    tenant_scope_params,
    verified_memory_scope_cypher,
)
from menhir.domain.recall_visibility import default_recall_visibility_cypher
from menhir.infrastructure.publish_fence import NewText
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
from menhir.infrastructure.scalar_read_guards import (
    SCALAR_ERASURE_CLEAR,
    SCALAR_SOURCE_VERIFIED_OR_ABSENT,
    scalar_assertion_erasure_gate,
    scalar_assertion_visible,
    scalar_effective_by_cutoff,
    scalar_episode_visible,
    scalar_erasure_gate,
    scalar_erasure_lookups,
    scalar_row_visible,
    scalar_source_lookup,
    scalar_view_erasure_gate,
    scalar_view_sources_check,
    scalar_view_visible,
)

try:  # neo4j is a hard runtime dep; guard the import so unit imports without the driver still load.
    from neo4j.exceptions import ConstraintError as _Neo4jConstraintError
except Exception:  # pragma: no cover - driver always present in the running service
    _Neo4jConstraintError = ()  # type: ignore[assignment]

logger = logging.getLogger(__name__)


def _operation_filter(operation: str, listed_ops_cypher: str) -> str:
    """The listed operations always; counting occurrences only when $include_occurrences. An
    operation the table does not know matches neither, so it is never listed."""
    return (f"({operation} IN {listed_ops_cypher}"
            f" OR ($include_occurrences AND {operation} IN {COUNTING_OCCURRENCE_OPS_CYPHER}))")


_PROVENANCE_OPERATION_FILTER = _operation_filter("a.operation", VALUE_CLAIM_OPS_CYPHER)
_HISTORY_OPERATION_FILTER = _operation_filter("r.operation", HISTORY_VALUE_OPS_CYPHER)
_RELATED_EVIDENCE_OCCURRENCE = f"a.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER}"


def _scalar_page_payload(
    key: str, row: dict[str, Any], *, total: int, offset: int, limit: int,
) -> dict[str, Any]:
    """A separate count is advisory; a short observed page must not offer a stale cursor."""
    items = [dict(item) for item in (row.get(key) or [])]
    end = offset + len(items)
    # A concurrent shrink can leave the count above the end of the actual page (or leave
    # an empty page). Do not issue a cursor until a complete page and the count support it.
    next_offset = end if len(items) == limit and end < total else None
    # Conversely, a nonempty page establishes a lower bound even after a concurrent add.
    # An empty page does not establish that any skipped item still exists.
    observed_total = max(total, end) if items else total
    return {key: items, "total": observed_total, "next_offset": next_offset}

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
    normalize_history_entry,
    _now,
    _parse_dt,
    _render_timeline,
    _scalar_norm,
    _timeline_sig,
    _timeline_surface,
)

class ScalarViewRepositoryMixin:
    @property
    def _scalar_view_dialect(self) -> CypherDialect:
        """All scalar View statements use the renderer for the executing store."""
        return dialect_for(self.neo4j)

    def _fetch_current(
        self, kind_name: str, key: str, *, view_class: ViewClass = ViewClass.FACT
    ) -> dict[str, Any] | None:
        """Current version for a (kind, key), parsed by the kind. Read projection lives in the
        kind (`read_fields`), so the value-slot definition is SSOT across write and read.
        Label-scoped so a FACT read never returns a METRIC of the same key, and vice versa.

        Direct getters remain authoritative inspection surfaces: an ineligible row is returned, not
        hidden. ``recall_eligible`` is an attached read-side decision for context callers; it is false
        for OPERATOR, retired, unstamped, noncurrent, or provenance-invalid Views, and while an erase
        covers the View or one of its sources.
        """
        kind = self.KINDS[kind_name]
        label = _label_for(view_class)
        native = self._scalar_view_dialect.native
        lookup = (
            "CALL { WITH n OPTIONAL MATCH (e)-[:MENTIONS]->(n) RETURN collect(e) AS view_evidence }"
            if native else ""
        )
        visibility = default_recall_visibility_cypher(
            "n", incoming_evidence="view_evidence" if native else None, native=native
        )
        rows = self._execute(
            f"MATCH (n:{label} {{view_kind:$kind}}) WHERE n.view_key=$k AND coalesce(n.view_current, true) "
            f"{lookup} {scalar_view_sources_check('n')} {scalar_erasure_lookups('n')} "
            f"RETURN {kind.read_fields}, "
            f"CASE WHEN {visibility} AND {SCALAR_ERASURE_CLEAR} AND withheld_view_sources = 0 "
            "THEN true ELSE false END AS recall_eligible LIMIT 1",
            {"k": key, "kind": kind_name},
        )
        if not rows:
            return None
        row = dict(rows[0])
        parsed = kind.parse(row)
        parsed["recall_eligible"] = bool(row.get("recall_eligible"))
        return parsed

    @property
    def _view_evidence_lookup(self) -> str:
        return (
            "CALL { WITH n OPTIONAL MATCH (e)-[:MENTIONS]->(n) RETURN collect(e) AS view_evidence }"
            if self._scalar_view_dialect.native else ""
        )

    @property
    def _view_visibility(self) -> str:
        return default_recall_visibility_cypher(
            "n",
            incoming_evidence="view_evidence" if self._scalar_view_dialect.native else None,
            native=self._scalar_view_dialect.native,
        )

    @property
    def _view_visibility_filter(self) -> str:
        fields = "n, view_evidence" if self._scalar_view_dialect.native else "n"
        return self._view_evidence_lookup + " WITH " + fields + " WHERE " + self._view_visibility

    # ------------------------------------------------------------------ counter (QuantState) API

    def record_counter(
        self, *, subject: str, counter: str, value: float, read_epoch: int | NewText,
        namespace: str | None = None, valid_at: str | None = None, source: str = "consolidation", source_confidence: float = 0.6,
        episode_uuids: list[str] | None = None, name_embedding: list[float] | None = None,
        audit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Upsert the current value for (subject, counter) as a kind='counter' View. Return dict
        keeps `qs_key`/`value` for back-compat. `audit` is provenance-only node metadata (never
        signature, never embedding) — e.g. the perception gate's decision receipt."""
        res = self.record(
            "counter", subject=subject, namespace=namespace, source=source, read_epoch=read_epoch,
            source_confidence=source_confidence, name_embedding=name_embedding, audit_props=audit,
            counter=counter, value=float(value), valid_at=valid_at,
            episode_uuids=list(episode_uuids or []),
        )
        res["qs_key"] = res["view_key"]
        res["value"] = float(value)
        return res

    def record_scalar_state(
        self, *, subject: str, subject_uuid: str, attribute: str, scope: str, value_kind: str,
        unit: str, value: Any, read_epoch: int | NewText, display: str | None = None,
        namespace: str | None = None,
        valid_at: str | None = None, source: str = "scalar-state",
        source_confidence: float = 0.6, episode_uuids: list[str] | None = None,
        name_embedding: list[float] | None = None, audit: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Upsert the current value for an entity-anchored typed slot as a kind='scalar_state' View.
        Identity is `subject_uuid` (the resolved entity), while `subject` is the display surface.

        The `audit` receipt (contributor ids + effective tier) is passed as BOTH audit_props (the
        create / new-version path) AND refresh_props (the unchanged-VALUE path), so a same-value fold
        whose contributors/authority changed still updates the stamped snapshot instead of leaving a
        stale tier on the node. Authority's source of truth is still the event log (read at recall
        time via ScalarStateService), but the node snapshot never contradicts it."""
        res = self.record(
            "scalar_state", subject=subject, subject_uuid=subject_uuid, namespace=namespace,
            read_epoch=read_epoch,
            source=source, source_confidence=source_confidence, name_embedding=name_embedding,
            audit_props=audit, refresh_props=audit, authoritative=True,
            attribute=attribute, scope=scope, value_kind=value_kind, unit=unit,
            value=value, display=display, valid_at=valid_at,
            episode_uuids=list(episode_uuids or []),
        )
        return res

    def fetch_scalar_state(
        self, *, subject_uuid: str, attribute: str, scope: str, value_kind: str, unit: str,
        namespace: str | None = None,
    ) -> dict[str, Any] | None:
        kind = self.KINDS["scalar_state"]
        disc = kind.key_discriminator(
            {"attribute": attribute, "scope": scope, "value_kind": value_kind, "unit": unit})
        return self._fetch_current(
            "scalar_state", self._key(namespace, subject_uuid, disc, subject_uuid=subject_uuid))

    def list_scalar_state_views(
        self, *, subject_uuid: str, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Current kind='scalar_state' Views for one resolved entity (by view_subject_uuid) — the
        rebuild's reconciliation input: it retires any slot not in the freshly-folded desired set."""
        rows = self._execute(
            f"""
            MATCH (n:Entity {{view_kind:'scalar_state', view_subject_uuid:$u}})
            WHERE coalesce(n.view_current, true) AND {tenant_scope_cypher('n')}
            RETURN n.uuid AS uuid, n.view_key AS view_key, n.ss_attribute AS attribute,
                   n.ss_scope AS scope, n.ss_kind AS value_kind, n.ss_unit AS unit,
                   n.group_id AS namespace
            """,
            {"u": subject_uuid, **tenant_scope_params(namespace)},
        )
        return [dict(r) for r in rows]

    def draw_scalar_state_provenance_edges(
        self, *, view_uuid: str, anchor_id: str | None,
        contributed_delta_ids: list[str], superseded_anchor_ids: list[str],
    ) -> dict[str, int]:
        """Phase 3 (decision 7.D/§10.D, G11): rewrite a scalar_state View's provenance edges to the
        exact fold inputs, LABELED to match the fold's algebra (a COMPUTED head has no single source):
          - `CURRENT_ANCHOR`   -> the anchoring absolute the head is computed from,
          - `CONTRIBUTED_TO`   -> each APPLIED delta (a LIVE input to the current value),
          - `SUPERSEDED_ANCHOR`-> each EXCLUDED prior anchor (a replaced absolute / a pre-anchor
                                  unapplied delta) -- supersession is reserved for exclusion, never a
                                  live contributor.
        ATOMIC + idempotently crash-repairable (G11): the whole managed edge set is DELETED and redrawn
        in ONE statement/transaction, so a rebuild never leaves two `CURRENT_ANCHOR`s or a stale
        `CONTRIBUTED_TO`, and a mid-rebuild crash is repaired by the next rebuild's redraw. Edges MERGE
        onto EXISTING :TypedAssertion nodes only (MATCH, never MERGE a node -- never creates a stub).
        Returns the drawn counts per label."""
        anchor_ids = [anchor_id] if anchor_id else []
        rows = self._execute(
            """
            MATCH (v:Entity {uuid: $view_uuid})
            OPTIONAL MATCH (v)-[r:CURRENT_ANCHOR|CONTRIBUTED_TO|SUPERSEDED_ANCHOR]->()
            DELETE r
            WITH DISTINCT v
            CALL {
                WITH v
                UNWIND $anchor_ids AS aid
                MATCH (a:TypedAssertion {assertion_id: aid})
                MERGE (v)-[:CURRENT_ANCHOR]->(a)
                RETURN count(*) AS ca
            }
            CALL {
                WITH v
                UNWIND $delta_ids AS did
                MATCH (d:TypedAssertion {assertion_id: did})
                MERGE (v)-[:CONTRIBUTED_TO]->(d)
                RETURN count(*) AS cd
            }
            CALL {
                WITH v
                UNWIND $superseded_ids AS sid
                MATCH (s:TypedAssertion {assertion_id: sid})
                MERGE (v)-[:SUPERSEDED_ANCHOR]->(s)
                RETURN count(*) AS cs
            }
            RETURN ca, cd, cs
            """,
            {"view_uuid": view_uuid, "anchor_ids": anchor_ids,
             "delta_ids": list(contributed_delta_ids or []),
             "superseded_ids": list(superseded_anchor_ids or [])},
        )
        r = rows[0] if rows else {}
        return {"current_anchor": int(r.get("ca") or 0),
                "contributed_to": int(r.get("cd") or 0),
                "superseded_anchor": int(r.get("cs") or 0)}

    def fetch_current_scalar_view_for_slot(
        self, *, subject_uuid: str, attribute: str, scope: str, value_kind: str, unit: str,
        namespace: str | None = None,
    ) -> dict[str, Any] | None:
        """The CURRENT scalar_state View for one slot (Phase 4a.4 deterministic injection).

        Resolves the authoritative current value by SLOT-KEYED lookup, INDEPENDENT of embedding rank --
        the recall injection uses this so the current View is present even when it did not win ranking
        (the G5 stale-counter failure). Returns uuid + folded `ss_value` + the retrieval-surface name +
        view_key, or None when the slot has no current View (abstained/expired -> current unknown, by
        design). Scoped by namespace (C.4.4) so it never returns another tenant's View.

        The direct getter remains authoritative. Its result includes ``recall_eligible`` so the
        recall pipeline can reject an ineligible projection without hiding it from inspection.
        """
        rows = self._execute(
            f"""
            MATCH (n:Entity {{view_kind:'scalar_state', view_subject_uuid:$u,
                              ss_attribute:$attr, ss_kind:$vk}})
            WHERE coalesce(n.view_current, true) AND {tenant_scope_cypher('n')}
              AND coalesce(n.ss_scope, '') = $scope AND coalesce(n.ss_unit, '') = $unit
            {self._view_evidence_lookup}
            {scalar_view_sources_check("n")}
            {scalar_erasure_lookups("n")}
            RETURN n.uuid AS uuid, n.ss_value AS value,
                   {memory_scope_projection_cypher("n")},
                   coalesce(n['view_name'], n.name) AS name, n.view_key AS view_key,
                   n.ss_attribute AS attribute, n.view_subject_uuid AS subject_uuid,
                   toString(n.valid_at) AS valid_at, n.scalar_basis AS scalar_basis,
                   n.count_uncertain AS count_uncertain, n.count_actions AS count_actions,
                   n.count_items AS count_items,
                   CASE WHEN {self._view_visibility} AND {scalar_row_visible("n")}
                                  AND {verified_memory_scope_cypher("n")}
                                  AND {SCALAR_ERASURE_CLEAR} AND withheld_view_sources = 0
                        THEN true ELSE false END AS recall_eligible
            // '' and 'default' key separate Views, so one slot can have both: the caller's wins.
            ORDER BY CASE WHEN n.view_key STARTS WITH $silo_prefix THEN 0 ELSE 1 END, n.view_key
            LIMIT 1
            """,
            {"u": subject_uuid, "attr": attribute, "vk": value_kind,
             "scope": scope or "", "unit": unit or "", "silo_prefix": f"{(namespace or '').strip()}::",
             **tenant_scope_params(namespace)},
        )
        if not rows:
            return None
        row = dict(rows[0])
        row["namespace"] = projected_memory_scope(row)
        return row

    def _scalar_provenance_read(self, relationship: str, operation_filter: str) -> str:
        """Use identical eligibility for total/page at one effective-time cutoff.

        Use the assertion's world-time stamp, not receipt time, or an end-of-validity gate:
        already-ended assertions can be legitimate history. The edge's display time is unchanged.
        """
        dialect = self._scalar_view_dialect
        effective = scalar_effective_by_cutoff(dialect)
        owner = same_memory_scope_cypher(
            "v", "a", dialect=dialect, right_scheme=TenancyScheme.NAMESPACE_PROPERTY,
        )
        return f"""
            MATCH (v:Entity {{uuid: $view_uuid}})-[{relationship}]->(a:TypedAssertion)
            WHERE {verified_memory_scope_cypher("v")} AND {owner}
              AND {scalar_view_visible("v")} AND {scalar_assertion_visible("a")}
              AND {operation_filter}
            {effective}
            {scalar_erasure_gate("v", "r, v, a")}
            {scalar_erasure_gate("a", "r, a", id_prop="episode_uuid")}
            {scalar_source_lookup(dialect)}
            WITH r, a, turn, episode
            WHERE {SCALAR_SOURCE_VERIFIED_OR_ABSENT}
        """

    def fetch_scalar_authority_contributors(
        self, *, view_uuid: str, limit: int = 8, offset: int = 0,
        namespace: str | None = None, include_occurrences: bool = True,
    ) -> dict[str, Any]:
        """Return a bounded, relation-labeled provenance window for one scalar View (7.J).

        ``include_occurrences=False`` (counting off) hides counting-lane occurrence contributors.

        Ordering is narration-safe: current anchor first, live deltas chronologically, then excluded
        prior anchors newest-first. ``total`` + ``next_offset`` form the expand-by-View cursor without
        dumping an unbounded timeline into ordinary recall.
        """
        safe_limit = max(1, min(int(limit), 50))
        safe_offset = max(0, int(offset))
        eligibility = self._scalar_provenance_read(
            "r:CURRENT_ANCHOR|CONTRIBUTED_TO|SUPERSEDED_ANCHOR", _PROVENANCE_OPERATION_FILTER,
        )
        params = {"view_uuid": view_uuid, "include_occurrences": bool(include_occurrences),
                  "scalar_read_cutoff": datetime.now(timezone.utc).isoformat(),
                  **tenant_scope_params(namespace), **same_memory_scope_params()}
        total_rows = self._execute(eligibility + " RETURN count(*) AS total", params=params)
        total = int(total_rows[0].get("total") or 0) if total_rows else 0
        # CF-113: page the eligible rows before materialising their content.
        rows = self._execute(
            eligibility + """
            WITH r, a, turn, episode,
                 CASE type(r) WHEN 'CURRENT_ANCHOR' THEN 0
                              WHEN 'CONTRIBUTED_TO' THEN 1 ELSE 2 END AS relation_rank
            ORDER BY relation_rank ASC,
                     CASE WHEN type(r) = 'CONTRIBUTED_TO' THEN a.valid_at END ASC,
                     CASE WHEN type(r) = 'SUPERSEDED_ANCHOR' THEN a.valid_at END DESC,
                     a.assertion_id ASC
            SKIP $offset
            LIMIT $limit
            WITH collect({
                assertion_id: a.assertion_id, relation: type(r), operation: a.operation,
                value: coalesce(a.value, a.value_json), stated_span: a.stated_span,
                valid_at: toString(a.valid_at), evidence_tier: a.evidence_tier,
                episode_uuid: coalesce(turn.turn_id, episode.uuid, ''),
                time_basis: a.time_basis, turn_text: turn.text
            }) AS contributors
            RETURN contributors
            """,
            params={**params, "limit": safe_limit, "offset": safe_offset},
        )
        return _scalar_page_payload(
            "contributors", dict(rows[0]) if rows else {},
            total=total, offset=safe_offset, limit=safe_limit,
        )

    def scalar_view_has_user_foundation(
        self, *, view_uuid: str, namespace: str | None = None,
    ) -> bool:
        """G14 slice 3 (decision 7.G/10.G basis gate): does this scalar_state View's head trace to an
        ADMITTED USER STATEMENT?

        The head is computed from its CURRENT_ANCHOR absolute (Phase 3 edge). A real SOURCE FOUNDATION
        exists iff that anchoring assertion was FOUNDED by a `declarant='user'` :TurnEvidence -- the
        admission captured at write time (ADR 0001), drawn by the slice-1 grounding Cypher. This is
        INDEPENDENT of `evidence_tier` (which stays an extraction-confidence signal only, 10.G): a
        probabilistic `agent`-tier extraction of an admitted user statement HAS a foundation here, while
        an `agent` extraction with no user admission (e.g. an Episodic fixture, no FOUNDS edge) does NOT.
        Namespace-scoped so a foundation never leaks across tenants. Returns False when the View has no
        CURRENT_ANCHOR (edges undrawn) or no user FOUNDS -- the safe advisory default."""
        dialect = self._scalar_view_dialect
        same_assertion_owner = same_memory_scope_cypher(
            "v", "a", dialect=dialect, right_scheme=TenancyScheme.NAMESPACE_PROPERTY,
        )
        rows = self._execute(
            f"""
            MATCH (v:Entity {{uuid: $view_uuid}})-[:CURRENT_ANCHOR]->(a:TypedAssertion)
            WHERE {verified_memory_scope_cypher("v")} AND {same_assertion_owner}
              AND {scalar_view_visible("v")} AND {scalar_assertion_visible("a")}
              AND NOT coalesce(a.superseded, false)
            {scalar_erasure_gate("v", "v, a")}
            {self._user_foundation_match}
            """,
            {"view_uuid": view_uuid, **tenant_scope_params(namespace), **same_memory_scope_params()},
        )
        return bool(rows and rows[0].get("founded"))

    def assertions_have_user_foundation(
        self, *, assertion_ids: list[str], namespace: str | None = None,
    ) -> bool:
        """G13/G14: True if ANY of the given assertions was FOUNDED by a `declarant='user'`
        :TurnEvidence -- the basis for an EXPIRY VERDICT to LEAD (the "I used to own X" statement was
        user-declared, not a probabilistic guess). Unlike scalar_view_has_user_foundation (which routes
        through a View's CURRENT_ANCHOR), an expired slot has NO current View, so the foundation is read
        directly off the expiry's contributor assertions. Namespace-scoped; False on empty input."""
        if not assertion_ids:
            return False
        rows = self._execute(
            f"""
            MATCH (a:TypedAssertion)
            WHERE a.assertion_id IN $ids AND {scalar_assertion_visible("a")}
              AND {tenant_scope_cypher("a", scheme=TenancyScheme.NAMESPACE_PROPERTY)}
            {self._user_foundation_match}
            """,
            {"ids": list(assertion_ids), **tenant_scope_params(namespace), **same_memory_scope_params()},
        )
        return bool(rows and rows[0].get("founded"))

    @property
    def _user_foundation_match(self) -> str:
        """Require a same-owner user foundation, not merely a matching positional edge."""
        turn_scope = same_memory_scope_cypher(
            "a", "te", dialect=self._scalar_view_dialect,
            right_scheme=TenancyScheme.NAMESPACE_PROPERTY,
        )
        return f"""
            MATCH (te:TurnEvidence {{declarant: 'user'}})-[:FOUNDS]->(a)
            WHERE te.turn_id = a.episode_uuid AND {turn_scope} AND {scalar_row_visible("te")}
              AND replace(toLower(trim(coalesce(te.source_kind, ''))), '-', '_') <> 'agent_quoted'
            {scalar_erasure_gate("te", "te", id_prop="turn_id")}
            RETURN count(te) > 0 AS founded
            """

    def verify_scalar_observation_sources(
        self, observations: list[dict[str, object]], *, namespace: str,
    ) -> set[str]:
        """Recheck a bounded observation batch without returning source text or identity."""
        if not observations:
            return set()
        if len(observations) > 10:
            raise ValueError("scalar freshness proof expects one observation page")
        # A binding or occurrence family can change after embedding retrieval. Verify
        # exactly the metadata that produced the slot and its effective-time comparison.
        identity_fields = ("assertion_id", "subject_uuid", "attribute", "scope",
                           "value_kind", "unit", "operation", "valid_at", "count_object", "count_family")
        snapshots = [{key: row.get(key) for key in identity_fields} for row in observations]
        optional_fields = ("scope", "unit", "count_object", "count_family")
        same_options = " AND ".join(
            f"coalesce(a.{key}, '') = coalesce(observed.{key}, '')" for key in optional_fields
        )
        rows = self._read_scalar_freshness_evidence(
            f"""
            UNWIND $observations AS observed
            MATCH (a:TypedAssertion)
            WHERE a.assertion_id = observed.assertion_id
              AND {tenant_scope_cypher("a", scheme=TenancyScheme.NAMESPACE_PROPERTY)}
            WITH observed, collect(DISTINCT a) AS matches
            WHERE size(matches) = 1
            WITH observed, matches[0] AS a
            WHERE {scalar_assertion_visible("a")}
              AND NOT coalesce(a.superseded, false)
              AND a.subject_uuid = observed.subject_uuid AND a.attribute = observed.attribute
              AND a.value_kind = observed.value_kind AND a.operation = observed.operation
              AND toString(a.valid_at) = observed.valid_at AND {same_options}
            """,
            "RETURN DISTINCT a.assertion_id AS assertion_id",
            # Verification must use the exact persisted spelling selected by the scalar lane.
            {"observations": snapshots, "tenant_namespaces": [namespace]},
            allow_absent_source=False,
        )
        return {str(row["assertion_id"]) for row in rows}

    def _read_scalar_freshness_evidence(
        self, selection: str, projection: str, params: dict[str, Any], *, allow_absent_source: bool,
    ) -> list[dict[str, Any]]:
        """Apply one read boundary and common erasure/source guards to freshness checks."""
        source = (
            SCALAR_SOURCE_VERIFIED_OR_ABSENT if allow_absent_source
            else "(turn IS NOT NULL OR episode IS NOT NULL)"
        )
        query = f"""
            {selection}
            {scalar_assertion_erasure_gate()}
            {scalar_source_lookup(self._scalar_view_dialect)}
            WITH a, turn, episode
            WHERE {source}
            {projection}
            """
        return self._execute(query, {**params, **same_memory_scope_params()})

    def newer_subject_assertions(
        self, *, subject_uuids: list[str], value_kind: str, before: datetime,
        namespace: str | None = None, limit: int = 500, include_occurrences: bool = False,
        count_match: bool = False,
    ) -> list[dict[str, Any]]:
        """Newest effective assertion per attribute and optional occurrence family.

        A page serves all leads about these subjects, not just one lead's timestamp.
        Order by newest world time first so callers can detect whether a full page
        may have omitted evidence after their lead. Shape families in Python with the
        same tokenizer as the count fold; do not infer claims from unknown operations.
        """
        if not subject_uuids:
            return []
        if not isinstance(before, datetime) or before.utcoffset() is None:
            raise ValueError("newer scalar evidence requires a valid effective-time cutoff")
        dialect = self._scalar_view_dialect
        effective = scalar_effective_by_cutoff(dialect, bindings="a", parameter="before")
        rows = self._read_scalar_freshness_evidence(
            f"""
            MATCH (a:TypedAssertion {{value_kind: $vk}})
            WHERE a.subject_uuid IN $us AND {scalar_assertion_visible("a")}
              AND NOT coalesce(a.superseded, false) AND a.attribute IS NOT NULL
              AND {tenant_scope_cypher("a", scheme=TenancyScheme.NAMESPACE_PROPERTY)}
              AND {_PROVENANCE_OPERATION_FILTER}
            {effective}
            """,
            f"""
            WITH a, ($count_match AND {_RELATED_EVIDENCE_OCCURRENCE}) AS reshape
            WITH a.attribute AS attribute,
                 CASE WHEN reshape THEN a.count_family END AS count_family,
                 CASE WHEN reshape THEN a.count_object END AS count_object,
                 max(a.valid_at) AS newest
            RETURN attribute, count_family, count_object, toString(newest) AS valid_at
            ORDER BY newest DESC, attribute, count_family, count_object
            LIMIT $limit
            """,
            {"us": list(subject_uuids), "vk": value_kind,
             "before": before.astimezone(timezone.utc).isoformat(),
             "limit": max(1, int(limit)), "include_occurrences": include_occurrences,
             "count_match": count_match and include_occurrences,
             **tenant_scope_params(namespace)},
            allow_absent_source=True,
        )
        return [dict(r) for r in rows]

    def retire_scalar_state(self, *, view_key: str) -> bool:
        """Expire a current scalar_state View with NO replacement (a slot that vanished or now
        abstains). Retires-in-place (view_current=false, expired_at) — the version is kept for
        audit, not deleted. Returns True if a current version was retired."""
        rows = self._execute(
            f"""
            MATCH (n:Entity {{view_kind:'scalar_state', view_key:$k}})
            WHERE coalesce(n.view_current, true)
            SET n.view_current = false, n.qs_current = false, n.expired_at = {self._instant_expression(None)},
                n.retired = true, n.last_accessed = {self._instant_expression(None)}
            REMOVE n.ss_view_key_current
            RETURN count(n) AS retired
            """,
            {"k": view_key},
        )
        return bool(rows and int(rows[0].get("retired") or 0) > 0)

    def retire_counters_superseded_by_scalar(self, *, namespace: str) -> int:
        """Phase 1 two-subsystem reconciliation (decision 7.A/10.A): retire counter Views that
        DUPLICATE a typed scalar slot.

        A stated-total counter (measure-keyed) and a typed `absolute` assertion (attribute-keyed) that
        were CO-EXTRACTED from the SAME episode with the SAME value and a numeric kind are the SAME fact
        under two keys; the typed ScalarStateView is authoritative, so the competing counter must stop
        surfacing in recall (it is the `rare coins=20` vs `owned=37` stale-counter bug). Bridge (7.I,
        Rule A -- deterministic, no fuzzy text match): counter.view_subject == assertion.subject_display
        AND assertion.episode_uuid is in the counter's episode_uuids AND toFloat(assertion.value) ==
        counter.view_value AND assertion.value_kind is numeric AND the assertion's slot has a CURRENT
        scalar_state View. Value is matched at the SHARED episode (the assertion may since be superseded
        -- the counter=20 matches the E1 absolute=20 even though the slot's current head is 37).

        ABSTAINS when a counter value-matches MORE THAN ONE distinct typed slot in its episodes (e.g.
        "I have 20 coins and 20 cards" -- ambiguous which quantity the counter is). Retires in-place
        (view_current=false, expired_at, retired) keeping the version for audit. Namespace-scoped and
        idempotent (a re-run finds no current counter to retire). Returns the count retired."""
        rows = self._execute(
            f"""
            MATCH (c:Entity {{view_kind:'counter', group_id:$ns}})
            WHERE coalesce(c.view_current, true) AND c.view_value IS NOT NULL
            MATCH (a:TypedAssertion {{namespace:$ns}})
            WHERE a.operation IN {SETS_VALUE_OPS_CYPHER}
              AND NOT coalesce(a.binding_pending, false)
              AND a.value_kind IN ['count', 'money', 'measurement']
              AND a.episode_uuid IN coalesce(c.episode_uuids, [])
              AND a.subject_display = c.view_subject
              AND toFloat(a.value) = toFloat(c.view_value)
            MATCH (v:Entity {{view_kind:'scalar_state', view_subject_uuid: a.subject_uuid, group_id:$ns}})
            WHERE coalesce(v.view_current, true)
              AND v.ss_attribute = a.attribute
              AND coalesce(v.ss_scope, '') = coalesce(a.scope, '')
              AND v.ss_kind = a.value_kind
              AND coalesce(v.ss_unit, '') = coalesce(a.unit, '')
            WITH c, collect(DISTINCT v.view_key) AS slots
            WHERE size(slots) = 1
            SET c.view_current = false, c.qs_current = false, c.expired_at = {self._instant_expression(None)},
                c.retired = true, c.retired_reason = 'superseded_by_typed_scalar_slot',
                c.last_accessed = {self._instant_expression(None)}
            RETURN count(c) AS retired
            """,
            {"ns": namespace},
        )
        return int(rows[0].get("retired") or 0) if rows else 0

    # ------------------------------------------------------------------ scalar_history API

    def record_scalar_history(
        self, *, subject: str, subject_uuid: str, attribute: str, scope: str, value_kind: str,
        unit: str, entries: list[Any], history_signature: str,
        operation_counts: dict[str, int], entry_count: int,
        payload_entry_count: int | None = None, omitted_entry_count: int | None = None,
        first_valid_at: str, last_valid_at: str, read_epoch: int | NewText,
        namespace: str | None = None, source: str = "scalar-history",
        source_confidence: float = 0.6, episode_uuids: list[str] | None = None,
        name_embedding: list[float] | None = None, audit: dict[str, Any] | None = None,
        recallable: bool = False,
    ) -> dict[str, Any]:
        """Upsert the current scalar_history View for an entity-anchored typed slot.

        Identity mirrors scalar_state: `subject_uuid`-anchored with the same slot hash.
        Written authoritatively (replaces provenance on unchanged-signature path).

        ``recallable`` is deliberately explicit and fail-closed. The projection service passes its
        ``scalar_history_enabled`` setting through this sink call; direct or older callers that omit
        the signal therefore remain OPERATOR. Inferring recallability from source or payload shape
        would silently defeat feature rollback.
        """
        res = self.record(
            "scalar_history", subject=subject, subject_uuid=subject_uuid, namespace=namespace,
            read_epoch=read_epoch,
            source=source, source_confidence=source_confidence, name_embedding=name_embedding,
            audit_props=audit, refresh_props=audit, authoritative=True,
            attribute=attribute, scope=scope, value_kind=value_kind, unit=unit,
            entries=entries, history_signature=history_signature,
            operation_counts=operation_counts, entry_count=entry_count,
            history_entry_count=entry_count,
            payload_entry_count=(len(entries) if payload_entry_count is None else payload_entry_count),
            omitted_entry_count=(
                max(0, int(entry_count) - len(entries))
                if omitted_entry_count is None else omitted_entry_count
            ),
            first_valid_at=first_valid_at, last_valid_at=last_valid_at,
            recallable=bool(recallable),
            episode_uuids=list(episode_uuids or []),
        )
        return res

    def fetch_scalar_history(
        self, *, subject_uuid: str, attribute: str, scope: str, value_kind: str, unit: str,
        namespace: str | None = None,
    ) -> dict[str, Any] | None:
        """The CURRENT scalar_history View for one slot.

        Direct inspection is unfiltered; context callers consume the attached ``recall_eligible``.
        """
        kind = self.KINDS["scalar_history"]
        disc = kind.key_discriminator(
            {"attribute": attribute, "scope": scope, "value_kind": value_kind, "unit": unit})
        return self._fetch_current(
            "scalar_history", self._key(namespace, subject_uuid, disc, subject_uuid=subject_uuid))

    def list_scalar_history_views(
        self, *, subject_uuid: str, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Current kind='scalar_history' Views for one resolved entity (by view_subject_uuid).

        Used by the rebuild's reconciliation: retire any history View whose slot is absent
        from the freshly-projected desired set."""
        rows = self._execute(
            f"""
            MATCH (n:Entity {{view_kind:'scalar_history', view_subject_uuid:$u}})
            WHERE coalesce(n.view_current, true) AND {tenant_scope_cypher('n')}
            RETURN n.uuid AS uuid, n.view_key AS view_key, n.ss_attribute AS attribute,
                   n.ss_scope AS scope, n.ss_kind AS value_kind, n.ss_unit AS unit,
                   n.group_id AS namespace
            """,
            {"u": subject_uuid, **tenant_scope_params(namespace)},
        )
        return [dict(r) for r in rows]

    def list_recall_visible_scalar_history_views(
        self, *, subject_uuid: str, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        """Agent-facing sibling of `list_scalar_history_views`: recall-visible Views only.

        Required because delete repair rebuilds history with the flag off as OPERATOR-audience
        Views; test_recall_timeline_history_visibility_live covers that path."""
        rows = self._execute(
            f"""
            MATCH (n:Entity {{view_kind:'scalar_history', view_subject_uuid:$u}})
            WHERE coalesce(n.view_current, true) AND {tenant_scope_cypher('n')}
            {self._view_visibility_filter}
            {scalar_view_erasure_gate("n", "n")}
            RETURN DISTINCT n.uuid AS uuid, n.view_key AS view_key, n.ss_attribute AS attribute,
                   n.ss_scope AS scope, n.ss_kind AS value_kind, n.ss_unit AS unit,
                   n.group_id AS namespace, {memory_scope_projection_cypher('n')}
            ORDER BY uuid, view_key
            """,
            {"u": subject_uuid, **tenant_scope_params(optional_recall_namespace(namespace))},
        )
        return [dict(r) for r in rows]

    def list_scalar_history_views_for_namespace(
        self, *, namespace: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Bounded, namespace-scoped history-slot discovery independent of authority search.

        The advisory history lane may run while scalar-state authority is disabled, so it cannot
        depend on an observation hit or an already-ranked entity to discover eligible slots.
        """
        rows = self._execute(
            f"""
            MATCH (n:Entity {{view_kind:'scalar_history'}})
            WHERE coalesce(n.view_current, true)
              // Both persisted spellings of the default silo ('' and 'default') match.
              AND {tenant_scope_cypher('n')}
            {self._view_visibility_filter}
            {scalar_view_erasure_gate("n", "n")}
            RETURN n.uuid AS uuid, n.view_subject AS subject,
                   n.view_subject_uuid AS subject_uuid,
                   n.ss_attribute AS attribute, n.ss_scope AS scope,
                   n.ss_kind AS value_kind, n.ss_unit AS unit,
                   n.group_id AS namespace
            ORDER BY n.view_subject_uuid, n.ss_attribute, n.ss_scope,
                     n.ss_kind, n.ss_unit, n.uuid
            LIMIT $limit
            """,
            {**tenant_scope_params(namespace or ""), "limit": max(1, min(int(limit), 500))},
        )
        return [dict(r) for r in rows]

    def retire_scalar_history(self, *, view_key: str) -> bool:
        """Expire a current scalar_history View with NO replacement. Returns True if retired."""
        rows = self._execute(
            f"""
            MATCH (n:Entity {{view_kind:'scalar_history', view_key:$k}})
            WHERE coalesce(n.view_current, true)
            SET n.view_current = false, n.qs_current = false, n.expired_at = {self._instant_expression(None)},
                n.retired = true, n.last_accessed = {self._instant_expression(None)}
            RETURN count(n) AS retired
            """,
            {"k": view_key},
        )
        return bool(rows and int(rows[0].get("retired") or 0) > 0)

    def draw_scalar_history_entries(
        self, *, view_uuid: str, entries: list[Any],
    ) -> dict[str, int]:
        """Atomically rewrite a scalar_history View's HISTORY_ENTRY edges to the exact ordered
        assertion set. Removes stale edges and merges the complete ordered current set in one
        transaction so a crash never leaves a mixed contributor set.

        Each edge carries: ordinal (0-based position), operation, valid_at.

        Returns drawn edge count."""
        if not entries:
            # Clear any existing HISTORY_ENTRY edges.
            self._execute(
                """
                MATCH (v:Entity {uuid: $view_uuid})-[r:HISTORY_ENTRY]->()
                DELETE r
                """,
                {"view_uuid": view_uuid},
            )
            return {"history_entries": 0}

        # Normalize and validate the entire set BEFORE the query deletes any prior edges.
        # This accepts the real HistoryEntry dataclass as well as arbitrary Mapping objects.
        normalized = [normalize_history_entry(e, index=i) for i, e in enumerate(entries)]
        entry_params = [
            {
                "assertion_id": e["assertion_id"],
                "ordinal": i,
                "operation": e["operation"],
                "valid_at": e["valid_at"],
            }
            for i, e in enumerate(normalized)
        ]

        rows = self._execute(
            """
            MATCH (v:Entity {uuid: $view_uuid})
            OPTIONAL MATCH (v)-[r:HISTORY_ENTRY]->()
            DELETE r
            WITH DISTINCT v
            UNWIND $entries AS entry
            MATCH (a:TypedAssertion {assertion_id: entry.assertion_id})
            MERGE (v)-[he:HISTORY_ENTRY {ordinal: entry.ordinal}]->(a)
            SET he.operation = entry.operation, he.valid_at = entry.valid_at
            RETURN count(*) AS drawn
            """,
            {"view_uuid": view_uuid, "entries": entry_params},
        )
        drawn = int(rows[0].get("drawn") or 0) if rows else 0
        return {"history_entries": drawn}

    def list_scalar_history_entries(
        self, *, view_uuid: str, offset: int | None = 0, limit: int = 16,
        namespace: str | None = None, include_occurrences: bool = True,
    ) -> dict[str, Any]:
        """Paginated HISTORY_ENTRY contributors for one scalar_history View.

        Ordered by ordinal (chronological); offset=None selects the latest page.
        Returns {entries, total, next_offset}.
        ``include_occurrences=False`` (counting off) hides occurrence entries of a stale View."""
        safe_limit = max(1, min(int(limit), 50))
        scope_params = {
            **tenant_scope_params(optional_recall_namespace(namespace)), **same_memory_scope_params(),
        }
        eligibility = self._scalar_provenance_read("r:HISTORY_ENTRY", _HISTORY_OPERATION_FILTER)
        source_scope = same_memory_scope_cypher("a", "source_ep", dialect=self._scalar_view_dialect)
        params = {"view_uuid": view_uuid, **scope_params, "include_occurrences": bool(include_occurrences),
                  "scalar_read_cutoff": datetime.now(timezone.utc).isoformat()}
        total_rows = self._execute(eligibility + " RETURN count(*) AS total", params)
        total = int(total_rows[0].get("total") or 0) if total_rows else 0
        # offset=None selects the latest page. Link hydration follows the page cap.
        safe_offset = max(0, total - safe_limit) if offset is None else max(0, int(offset))
        rows = self._execute(
            eligibility + f"""
            WITH r AS he, a, turn AS te, episode AS legacy_ep ORDER BY he.ordinal ASC
            SKIP $offset
            LIMIT $limit
            CALL {{
                WITH a, te
                MATCH (source_ep:Episodic)-[:ADMITTED_ON]->(te)
                WHERE {source_scope} AND {scalar_episode_visible("source_ep")}
                {scalar_erasure_gate("source_ep", "source_ep")}
                WITH DISTINCT source_ep.uuid AS source_uuid ORDER BY source_uuid ASC
                RETURN collect(source_uuid) AS admitted_episode_uuids
            }}
            WITH he, a, te, legacy_ep, admitted_episode_uuids ORDER BY he.ordinal ASC
            WITH collect({{
                assertion_id: a.assertion_id, ordinal: he.ordinal,
                operation: he.operation, value: coalesce(a.value, a.value_json),
                stated_span: a.stated_span, valid_at: he.valid_at,
                time_basis: a.time_basis,
                turn_text: CASE WHEN he.operation IN {COUNTING_OCCURRENCE_OPS_CYPHER}
                                THEN te.text ELSE null END,
                evidence_tier: a.evidence_tier,
                episode_uuid: CASE WHEN te IS NULL THEN coalesce(legacy_ep.uuid, '')
                                   ELSE coalesce(admitted_episode_uuids[0], CASE WHEN coalesce(te.evidence_finalized, false) THEN te.turn_id END, '') END,
                source_episode_uuid: CASE WHEN te IS NULL THEN coalesce(legacy_ep.uuid, '')
                                          ELSE coalesce(admitted_episode_uuids[0], '') END,
                turn_id: CASE WHEN te IS NULL THEN '' ELSE coalesce(te.turn_id, '') END
            }}) AS entries
            RETURN entries
            """,
            {**params, "offset": safe_offset, "limit": safe_limit},
        )
        return _scalar_page_payload(
            "entries", dict(rows[0]) if rows else {},
            total=total, offset=safe_offset, limit=safe_limit,
        )
