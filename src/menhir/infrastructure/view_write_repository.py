"""Generic View registration, version writing, and provenance persistence."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.neo4j import Neo4jTransaction, SAGA_MUTATION_TIMEOUT_S
from menhir.infrastructure.view_kind_registry import resolve_view_kinds
from menhir.infrastructure.view_models import (
    _COUNT_TOKEN,
    _SHARED_STAMPS,
    AdmissionAuditKind,
    CounterKind,
    ScalarHistoryKind,
    ScalarStateKind,
    TimelineKind,
    ViewClass,
    ViewKind,
    _checked_template,
    _counter_retrieval_text,
    _is_older,
    _label_for,
    _log_missing_episodes,
    _normalize_entries,
    _normalize_episode_uuids,
    _now,
    _timeline_surface,
)

try:  # neo4j is a hard runtime dep; guard the import so unit imports without the driver still load.
    from neo4j.exceptions import ConstraintError as _Neo4jConstraintError
except Exception:  # pragma: no cover - driver always present in the running service
    _Neo4jConstraintError = ()  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_LOST_UPDATE_PREFIX = "View write refused: LOST UPDATE"


class ViewWriteConflict(ValueError):
    """The version this write was based on is no longer current (#604): a concurrent writer
    superseded it, or it was retired.

    No View node was created or changed; the namespace fence's lock stamp was. A caller whose
    write is append-shaped can retry, re-reading the current version. A ``ValueError`` so
    existing ``except ValueError`` callers still see it.
    """


# `_COUNT_TOKEN` is the placeholder for the supporting-event count inside a kind's
# `summary_template`. Provenance refresh computes the count inside Cypher so the union remains
# atomic, then substitutes the count into the template in the same statement.


class ViewWriteRepositoryMixin:
    """Single writer for View :Entity nodes (all kinds). Direct Neo4j CRUD.

    The `_write_version` core stamps + supersedes + links provenance identically for every kind;
    the registered `ViewKind` supplies the kind name, value slot, surface, signature, and read
    projection. That split IS the "one View shape, many folds" claim, with each kind as its SSOT."""

    #: registry — add a memory type by adding its ViewKind here, nothing else.
    KINDS: dict[str, ViewKind] = {k.name: k for k in (
        CounterKind(), TimelineKind(), AdmissionAuditKind(), ScalarStateKind(),
        ScalarHistoryKind())}

    def __init__(
        self,
        neo4j: Any,
        *,
        kinds: Mapping[str, ViewKind] | None = None,
    ) -> None:
        self.neo4j = neo4j
        self.KINDS = resolve_view_kinds(self.KINDS, kinds)

    @property
    def _is_falkor_write_plan(self) -> bool:
        return bool(getattr(self.neo4j, "_is_falkor_write_plan", False))

    @property
    def _is_falkor(self) -> bool:
        return isinstance(self.neo4j, FalkorLiteRepository) or self._is_falkor_write_plan

    @property
    def _embedding_expression(self) -> str:
        return "vecf32($emb)" if self._is_falkor else "$emb"

    def _instant_expression(self, parameter: str | None = None) -> str:
        if self._is_falkor:
            return "$" + (parameter or "view_now")
        return "datetime($" + parameter + ")" if parameter else "datetime()"

    def _execute(self, query: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        if not isinstance(self.neo4j, FalkorLiteRepository):
            return self.neo4j.execute(query, *args, **kwargs)
        params = dict((args[0] if args else kwargs.get("params")) or {})
        params["view_now"] = encode_instant(datetime.now(timezone.utc))
        for name in ("now", "valid_at", "after", "before"):
            if params.get(name) is not None:
                params[name] = encode_instant(params[name])
        if args:
            return self.neo4j.execute(query, params, *args[1:], **kwargs)
        return self.neo4j.execute(query, **{**kwargs, "params": params})

    def _execute_view_mutation(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        # An explicit transaction inherits its owner's timeout. Neo4j only
        # accepts the per-query timeout on the auto-commit path.
        if isinstance(self.neo4j, Neo4jTransaction):
            return self.neo4j.execute(query, params)
        return self._execute(query, params, timeout_s=SAGA_MUTATION_TIMEOUT_S)

    # ------------------------------------------------------------------ keys / surfaces (compat)

    @staticmethod
    def _key(namespace: str | None, subject: str, discriminator: str,
             *, subject_uuid: str | None = None) -> str:
        """Build the view_key. Identity is the text subject by default (every existing kind); when
        `subject_uuid` is supplied (scalar_state), the resolved entity UUID is the identity segment
        instead, so the key is entity-anchored, not text-anchored. A present-but-blank UUID is a bug
        (never silently fall back to text keying — that would recreate the rejected lexical sidecar)."""
        # Keep the persisted View identity byte-compatible with deployed rows.  Logical default
        # aliases are unified by tenant-scope reads and the namespace fence, but changing this
        # segment from ``default`` to ``""`` needs a staged data migration; doing it in the shared
        # writer would otherwise create a second current View beside an existing ``default::`` row.
        ns = (namespace or "").strip()
        if subject_uuid is not None:
            ident = subject_uuid.strip()
            if not ident:
                raise ValueError("subject_uuid must be non-blank when provided (scalar-state identity)")
            subj_seg = ident.lower()
        else:
            subj_seg = subject.strip().lower()
        return f"{ns}::{subj_seg}::{discriminator.strip().lower()}"

    def _kind_key(
        self, kind: ViewKind, namespace: str | None, subject: str, payload: dict[str, Any],
        *, subject_uuid: str | None = None,
    ) -> str:
        discriminator = kind.key_discriminator(payload)
        if kind.name in ViewWriteRepositoryMixin.KINDS:
            return self._key(namespace, subject, discriminator, subject_uuid=subject_uuid)
        identity = (subject_uuid if subject_uuid is not None else subject).strip().lower()
        if subject_uuid is not None and not identity:
            raise ValueError("subject_uuid must be non-blank when provided")
        # Built-in keys always contain the legacy separator. Extension keys
        # have their own format and include the kind and each identity field.
        parts = [kind.name, normalize_namespace(namespace), identity, discriminator.strip().lower()]
        digest = hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()
        return f"extension:{digest}"

    @staticmethod
    def retrieval_text(subject: str, counter: str, value: float) -> str:
        """Counter BM25/embedding surface (kept as a static for callers that pre-embed it)."""
        return _counter_retrieval_text(subject, counter, value)

    @staticmethod
    def _timeline_surface(subject: str, entries: list[dict[str, Any]]) -> str:
        return _timeline_surface(subject, _normalize_entries(entries))

    # ------------------------------------------------------------------ generic write

    def _resolve_evidence_anchors(
        self, episode_uuids: list[str], *, namespace: str | None,
    ) -> list[str]:
        """Normalize declared contributors to the anchor kind the View gate can accept.

        ``TypedAssertion.episode_uuid`` is a POLYMORPHIC anchor: the writer binds either an
        :Episodic (the legacy/fixture path) or a :TurnEvidence (the production ADR-0001 path that
        carries the declarant foundation) -- see typed_assertion_models.py's G14 bridge comment. The
        fold propagates whichever was stored, so a scalar View could declare either.

        But the shared FACT writer requires ``evidence_finalized = true``, and that is only ever set
        on :TurnEvidence (turn_evidence_repository.py) or on publication-intent artifacts. An
        Episodic-anchored contributor therefore made the write UNSATISFIABLE -- a 500 out of
        /api/phase3/run, not a degraded result -- while a TurnEvidence-anchored one succeeded. One
        fold could produce both.

        Episodic anchors are resolved through their ``ADMITTED_ON`` edge to the grounding
        :TurnEvidence, which is the same evidence reached the other way, so this only rewrites HOW
        the receipt names its anchor -- never WHICH evidence it claims. Tenant-scoped, so an
        Episodic can never be resolved onto a foreign silo's turn.

        Raises when an anchor cannot be resolved. That branch is deliberately LOUD: an empty receipt
        is NOT a safe fallback here the way it was for the OPERATOR-audience admission audit --
        scalar_state stamps ``view_audience = RECALL``, and view_live_provenance_cypher requires a
        non-empty receipt for RECALL views, so silently dropping contributors would publish a View
        that can never be recalled.
        """
        from menhir.domain.namespace import (
            normalize_namespace, tenant_scope_cypher, tenant_scope_params,
        )

        eps = [u for u in (episode_uuids or []) if u]
        if not eps:
            return []
        namespace_key = normalize_namespace(namespace)
        rows = self._execute(
            f"""
            UNWIND $eps AS eid
            OPTIONAL MATCH (te:TurnEvidence {{turn_id: eid}})
            WHERE {tenant_scope_cypher("te")}
            OPTIONAL MATCH (ep:Episodic {{uuid: eid}})
            WHERE {tenant_scope_cypher("ep")}
            OPTIONAL MATCH (ep)-[:ADMITTED_ON]->(a:TurnEvidence)
            WHERE {tenant_scope_cypher("a")}
            WITH eid, te.turn_id AS direct,
                 coalesce(ep.evidence_finalized, false) AS ep_finalized,
                 coalesce(ep.evidence_quarantined, false) AS ep_quarantined,
                 [t IN collect(DISTINCT a.turn_id) WHERE t IS NOT NULL] AS grounded
            RETURN eid, direct, ep_finalized, ep_quarantined, grounded
            """,
            {"eps": eps, **tenant_scope_params(namespace_key)},
        )
        by_eid = {str(r["eid"]): r for r in rows}
        resolved: list[str] = []
        unresolved: list[str] = []
        for eid in eps:
            row = by_eid.get(str(eid))
            if row is None:
                unresolved.append(f"{eid}: names no in-tenant evidence")
                continue
            if row.get("direct"):
                resolved.append(str(row["direct"]))
                continue
            # Already-valid evidence passes through UNCHANGED. The writer's gate accepts a finalized,
            # unquarantined :Episodic as readily as a :TurnEvidence -- publication intents can set
            # evidence_finalized on an episode (evidence_publication_intents.py's artifact_node MATCH
            # carries no label constraint, and the intent manifest includes resolved_episode_uuid).
            # That path is currently inert only because no GraphitiArtifactManifestService is wired,
            # which is a wiring gap and not a guarantee. Rewriting such an anchor would make this
            # resolver STRICTER than the gate it feeds and reject evidence the writer would accept.
            if row.get("ep_finalized") and not row.get("ep_quarantined"):
                resolved.append(str(eid))
                continue
            grounded = [str(t) for t in (row.get("grounded") or [])]
            if len(grounded) == 1:
                resolved.append(grounded[0])
            elif not grounded:
                unresolved.append(
                    f"{eid}: :Episodic anchor with no ADMITTED_ON grounding :TurnEvidence"
                )
            else:
                unresolved.append(
                    f"{eid}: :Episodic anchor grounded on {len(grounded)} turns (ambiguous)"
                )
        if unresolved:
            raise ValueError(
                "scalar View write refused before persistence: declared contributors could not be "
                "resolved to finalizable :TurnEvidence anchors -- " + "; ".join(unresolved)
            )
        # Order-stable dedup: two Episodic anchors can ground on one turn.
        seen: set[str] = set()
        return [u for u in resolved if not (u in seen or seen.add(u))]

    def record(self, kind_name: str, *, subject: str, subject_uuid: str | None = None,
               namespace: str | None = None,
               source: str = "consolidation", source_confidence: float = 0.6,
               name_embedding: list[float] | None = None,
               audit_props: dict[str, Any] | None = None,
               refresh_props: dict[str, Any] | None = None,
               authoritative: bool = False, **payload: Any) -> dict[str, Any]:
        """Kind-agnostic upsert. Resolves the ViewKind, builds key/surface/signature/value from it,
        and writes one shared-shape version. The public record_* methods are ergonomic wrappers.

        `subject_uuid` (optional): when given, the view_key is anchored on this resolved entity UUID
        instead of the text subject, while `view_subject` keeps the human-readable display. Existing
        kinds pass nothing and are byte-identical to before; only entity-anchored kinds (scalar_state)
        supply it.

        `audit_props` are provenance-only node properties (e.g. the perception gate's agreement/k/
        reason) — stamped onto the node but kept OUT of the signature (never trigger supersession)
        and OUT of the embedding/surface (never rank). A receipt, not a confidence signal."""
        kind = self.KINDS[kind_name]
        key = self._kind_key(kind, namespace, subject, payload, subject_uuid=subject_uuid)
        # Normalize provenance ONCE, before the surface is rendered, so the supporting-event count
        # quoted in the summary is the count actually stored on the node (plan D1: sorted, dedup).
        # Contributor anchors are normalized to the kind the gate below can accept BEFORE the
        # surface is rendered, because resolution can change the list (an Episodic maps to its
        # grounding :TurnEvidence, and two Episodic anchors can collapse onto one turn). Doing
        # it here rather than in each record_* wrapper is deliberate: this is the one point
        # every contributor-declaring writer crosses. record_scalar_state resolved its own
        # anchors while record_counter and record_scalar_history did not, which made those two
        # paths' writes unsatisfiable -- see _resolve_evidence_anchors.
        eps = _normalize_episode_uuids(
            self._resolve_evidence_anchors(
                list(kind.episode_uuids(payload) or []), namespace=namespace))
        payload["episode_uuids"] = eps
        name, summary = kind.surface(subject, payload)
        props = kind.write_props(subject, key, payload)
        guarded_turn: str | None = None
        if kind.guards_turn_evidence_uuid:
            props = dict(props)
            guarded_turn = str(props.pop("turn_evidence_uuid", None) or "").strip() or None
        # A kind kept out of the :Entity full-text index carries its text in view_name/view_summary
        # (readers coalesce them over name/summary). content is not indexed and keeps the summary.
        index_name, index_summary = name, summary
        if not kind.keyword_indexed:
            props = {**props, "view_name": name[:300], "view_summary": summary[:1000]}
            index_name, index_summary = "", ""
        # Authoritative rebuild replaces the projection with the deterministic result of the full
        # current log, so (a) it BYPASSES the LWW guard — a correction that moves the current value
        # backward in valid_at must install, not be rejected as a "late arrival"; and (b) on the
        # unchanged-signature path it fully re-renders every derived field, so a same-signature write
        # can never leave a stale surface. (valid_at is part of the scalar signature, so it is
        # identical on that path and needs no refresh.)
        effective_refresh = refresh_props
        if authoritative:
            effective_refresh = {
                "view_subject": subject.strip(),
                "name": index_name[:300], "summary": index_summary[:1000],
                "content": summary[:1000],
                **props,
                **(refresh_props or {}),
            }
        res = self._write_version(
            kind=kind.name, key=key, subject=subject, subject_uuid=subject_uuid,
            name=index_name, summary=index_summary, content=summary,
            sig=kind.signature(payload), extra_props=props, audit_props=audit_props,
            namespace=namespace, valid_at=kind.valid_at(payload) or _now(),
            source=source, source_confidence=source_confidence,
            episode_uuids=eps, name_embedding=name_embedding,
            require_newer=kind.lww_register and not authoritative, refresh_props=effective_refresh,
            replace_provenance=authoritative,
            summary_template=_checked_template(kind, subject, payload, summary, len(eps)),
            lifecycle_props=kind.view_stamps(payload),
            guarded_turn_evidence_uuid=guarded_turn,
        )
        res["view_value"] = props.get("view_value")
        return res

    def _current_by_key(
        self, key: str, *, view_class: ViewClass = ViewClass.FACT
    ) -> dict[str, Any] | None:
        """The current version for a view_key, or None. Label-scoped to view_class so a FACT
        and a METRIC sharing a key are independent (never supersede each other). Falls back to
        qs_key/qs_current so pre-View counter nodes still supersede (no migration needed)."""
        from menhir.infrastructure.graph_write_plan import GraphWritePlan

        label = _label_for(view_class)
        query = (
            f"MATCH (n:{label}) WHERE (n.view_key = $k OR n.qs_key = $k) "
            "AND coalesce(n.view_current, n.qs_current, true) "
            "RETURN n.uuid AS uuid, coalesce(n.view_sig, toString(n.qs_value)) AS sig, "
            "toString(n.valid_at) AS valid_at ORDER BY n.uuid LIMIT 1"
        )
        if isinstance(self.neo4j, GraphWritePlan):
            rows = self.neo4j.snapshot(query, {"k": key}, order_by=("uuid",))
        else:
            rows = self._execute(query, {"k": key})
        return dict(rows[0]) if rows else None

    def _write_version(
        self, *, kind: str, key: str, subject: str, name: str, summary: str, sig: str,
        extra_props: dict[str, Any], namespace: str | None, valid_at: str, source: str,
        source_confidence: float, episode_uuids: list[str], name_embedding: list[float] | None,
        require_newer: bool = False, audit_props: dict[str, Any] | None = None,
        view_class: ViewClass = ViewClass.FACT, node_uuid: str | None = None,
        refresh_props: dict[str, Any] | None = None, summary_template: str | None = None,
        subject_uuid: str | None = None, replace_provenance: bool = False,
        lifecycle_props: dict[str, str] | None = None, content: str | None = None,
        guarded_turn_evidence_uuid: str | None = None,
    ) -> dict[str, Any]:
        """The one place a View version is written. Idempotent on `sig`: unchanged -> refresh
        provenance/access only; changed -> create a fresh current version and supersede the prior
        one (kept, view_current=false, linked by SUPERSEDES). Recall stamps applied here so every
        kind is stamped identically. `extra_props` is the kind's value slot (+ compat).

        `view_class` selects the node label (FACT->:Entity, METRIC->:Metric). Supersession and
        current-lookup are label-scoped, so a FACT and a METRIC with the same key are independent
        and SUPERSEDES never crosses classes. METRIC writes reject semantic features (name
        embedding, episode provenance) here in the core -- defense in depth (plan A3/A4).

        `refresh_props` are stamped on the UNCHANGED-value path (where no new version is created).
        A same-value write still has fresh provenance -- e.g. a Metric's new receipt op id -- and
        the node must point at it (plan A4).

        `require_newer` (LWW registers, e.g. counter): a value CHANGE only supersedes when the
        incoming world-time `valid_at` is >= the current version's. A temporally-older event is
        stale and must NOT overwrite current (fold-algebra Law 1); it is skipped, current stays
        authoritative. Without this the reconcile is arrival-ordered and installs stale totals."""
        from menhir.domain.namespace import (
            normalize_namespace,
            silo_key_cypher,
            stamped_namespace,
            tenant_scope_cypher,
            tenant_scope_params,
        )

        label = _label_for(view_class)
        eps = _normalize_episode_uuids(episode_uuids)
        lifecycle = lifecycle_props or {
            "view_class": view_class.value,
            "view_subtype": kind,
            "view_audience": "OPERATOR",
        }
        refresh_props = {**lifecycle, **dict(refresh_props or {})}
        if view_class is ViewClass.METRIC and (name_embedding is not None or eps):
            raise ValueError(
                "METRIC views are instrumentation, not memories: they must not carry a "
                "name_embedding or episode provenance (plan A3)."
            )

        if self._is_falkor_write_plan:
            from menhir.infrastructure.falkor_atomic import FalkorAtomicWriteUnsupported

            if eps:
                raise FalkorAtomicWriteUnsupported(
                    "ViewRepository._write_version with evidence contributors cannot yet compose "
                    "into a Falkor write plan"
                )
            if guarded_turn_evidence_uuid:
                raise FalkorAtomicWriteUnsupported(
                    "ViewRepository._write_version with guarded_turn_evidence_uuid cannot yet "
                    "compose into a Falkor write plan"
                )
            if kind == "scalar_state":
                raise FalkorAtomicWriteUnsupported(
                    "ViewRepository._write_version for scalar_state cannot yet compose into a "
                    "Falkor write plan"
                )
            if view_class is ViewClass.FACT and replace_provenance:
                raise FalkorAtomicWriteUnsupported(
                    "ViewRepository._write_version with replace_provenance cannot yet compose "
                    "into a Falkor write plan"
                )

        now = datetime.now(timezone.utc).isoformat()
        namespace_key = normalize_namespace(namespace)
        ns_stamped = stamped_namespace(namespace)
        current = self._current_by_key(key, view_class=view_class)

        if current is not None and str(current.get("sig")) == str(sig):
            if self._is_falkor_write_plan:
                encoded_now = encode_instant(now)
                if view_class is ViewClass.FACT:
                    self.neo4j.add_step(
                        f"""
                        MERGE (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
                        ON CREATE SET f.generation = 0, f.created_at = {self._instant_expression('now')}
                        SET f.lock_nonce = $operation_id, f.locked_at = {self._instant_expression('now')}
                        WITH f
                        MATCH (n:Entity {{uuid: $u}})
                        WHERE coalesce(n.view_current, n.qs_current, true)
                          AND NOT coalesce(n.retired, false)
                        SET n.last_accessed = {self._instant_expression('now')},
                            n.view_fence_generation = f.generation
                        SET n += $refresh
                        """,
                        {
                            "namespace_key": namespace_key,
                            "operation_id": f"touch:{current['uuid']}:{encoded_now}",
                            "u": current["uuid"],
                            "now": encoded_now,
                            "refresh": dict(refresh_props or {}),
                        },
                        count_expression="1",
                        required=1,
                    )
                else:
                    self.neo4j.add_step(
                        f"MATCH (n:{label} {{uuid:$u}}) SET n.last_accessed={self._instant_expression('now')}, "
                        "n += $refresh",
                        {"u": current["uuid"], "now": encoded_now, "refresh": dict(refresh_props or {})},
                        count_expression="1",
                        required=1,
                    )
                return {"uuid": current["uuid"], "view_key": key, "kind": kind,
                        "created": False, "superseded": False}
            # An unchanged write refreshes access AND the provenance pointer -- it does not create a
            # new version (plan A4). `refresh_props` carries metric_last_receipt_op_id for a Metric:
            # a same-value fold still produces a NEW receipt, and the node must point at it. Without
            # this the node keeps the FIRST op's receipt id, so the saga's after-state fingerprint
            # (which expects THIS op's id) mismatches -> false drift -> NEEDS_REVIEW -> the write
            # fence then blocks every future write to that key. Same-value rewrites are the common
            # case for a telemetry fold, so that would brick the metric pipeline per key.
            if view_class is ViewClass.FACT and replace_provenance:
                # Authoritative rebuild REPLACES provenance with exactly the fold's contributor
                # episodes (union would keep a now-unsupported ep-old forever). Runs even with empty
                # eps so a shrunk contributor set prunes stale MENTIONS.
                prov = self._replace_fact_provenance(
                    current["uuid"], eps, now, summary_template=summary_template,
                    refresh_props=refresh_props, namespace=namespace,
                )
            elif view_class is ViewClass.FACT and eps:
                prov = self._refresh_fact_provenance(
                    current["uuid"], eps, now, summary_template=summary_template,
                    refresh_props=refresh_props, namespace=namespace,
                )
            elif view_class is ViewClass.FACT:
                namespace_key = normalize_namespace(namespace)
                touched = self._execute_view_mutation(
                    f"""
                    MERGE (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
                    ON CREATE SET f.generation = 0, f.created_at = {self._instant_expression('now')}
                    SET f.lock_nonce = $operation_id, f.locked_at = {self._instant_expression('now')}
                    WITH f
                    MATCH (n:Entity {{uuid: $u}})
                    WHERE coalesce(n.view_current, n.qs_current, true)
                      AND NOT coalesce(n.retired, false)
                    SET n.last_accessed = {self._instant_expression('now')},
                        n.view_fence_generation = f.generation
                    SET n += $refresh
                    RETURN n.uuid AS uuid
                    """,
                    {
                        "namespace_key": namespace_key,
                        "operation_id": f"touch:{current['uuid']}:{now}",
                        "u": current["uuid"],
                        "now": now,
                        "refresh": dict(refresh_props or {}),
                    },
                )
                if not touched:
                    # The version we read was superseded or retired after the read: the same
                    # lost race as the create path below, so the same typed conflict (#604).
                    raise ViewWriteConflict(
                        "FACT View refresh refused after concurrent lifecycle change"
                    )
                prov = {}
            else:
                self._execute_view_mutation(
                    f"MATCH (n:{label} {{uuid:$u}}) SET n.last_accessed={self._instant_expression('now')}, "
                    "n += $refresh RETURN n.uuid",
                    {"u": current["uuid"], "now": now, "refresh": dict(refresh_props or {})},
                )
                prov = {}
            return {"uuid": current["uuid"], "view_key": key, "kind": kind,
                    "created": False, "superseded": False, **prov}

        # LWW guard (fold-algebra Law 1): for a value register, never let a temporally-OLDER event
        # overwrite the current version. Keep current authoritative; do not create a stale current.
        if require_newer and current is not None and _is_older(valid_at, current.get("valid_at")):
            return {"uuid": current["uuid"], "view_key": key, "kind": kind,
                    "created": False, "superseded": False, "stale_skipped": True}

        # `node_uuid` lets the saga coordinator FREEZE the new version's uuid at PREPARE, so a
        # crash-replay recreates the same node instead of forking a competing one (plan A6/E3).
        new_uuid = node_uuid or str(uuid4())
        evidence_scope = tenant_scope_cypher("e")
        # Shared view identity + the kind's value slot, merged onto the fixed recall stamps.
        extra: dict[str, Any] = {
            "is_view": True, "view_kind": kind, "view_key": key,
            "view_subject": subject.strip(), "view_current": True, "view_sig": str(sig),
            **lifecycle,
            # entity-anchored identity (scalar_state): the resolved UUID drives the key while
            # view_subject keeps the display. Only stamped when supplied, so existing kinds unchanged.
            **({"view_subject_uuid": subject_uuid.strip()} if subject_uuid else {}),
            **extra_props,
            # audit receipt: provenance-only, excluded from sig above so it never supersedes, and
            # never embedded/surfaced so it never ranks. Drop None values (Neo4j has no null props).
            **{k: v for k, v in (audit_props or {}).items() if v is not None},
        }
        if view_class is ViewClass.FACT:
            # Durable, version-local provenance (plan D1). The UUID list is the audit receipt and
            # MENTIONS is the live retention edge. A current FACT may only be written when every UUID
            # resolves to live evidence; explicit evidence erasure retires the dependent View.
            extra["episode_uuids"] = eps
            extra["supporting_event_count"] = len(eps)
        # DB-level "one current per view_key" boundary for scalar_state ONLY (C.4.4.4). The property is
        # unique-constrained and carried ONLY by a CURRENT scalar_state node, so two independent workers
        # that both read "no current" and race to CREATE cannot both commit a view_current=true node for
        # the slot — the loser's tx fails the constraint. NULL on every other kind, so metric/FACT are
        # byte-identical. Removed from the superseded node below and on retire, so a legitimate new
        # version / re-materialization is free to claim the key.
        if self._is_falkor_write_plan:
            old_uuid = current["uuid"] if current is not None else None
            plan_query = f"""
            MERGE (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
            ON CREATE SET f.generation = 0, f.created_at = {self._instant_expression('now')}
            SET f.lock_nonce = $operation_id, f.locked_at = {self._instant_expression('now')}
            WITH f
            OPTIONAL MATCH (actual:{label})
            WHERE (actual.view_key = $key OR actual.qs_key = $key)
              AND coalesce(actual.view_current, actual.qs_current, true)
            WITH f, actual
            WHERE ($old IS NULL AND actual IS NULL) OR actual.uuid = $old
            OPTIONAL MATCH (old:{label} {{uuid: $old}})
            FOREACH (o IN CASE WHEN old IS NULL THEN [] ELSE [old] END |
                SET o.view_current = false, o.qs_current = false, o.superseded_by = $uuid,
                    o.expired_at = {self._instant_expression('now')}, o.last_accessed = {self._instant_expression('now')})
            WITH f, old
            CREATE (n:{label} {{
                uuid: $uuid, name: $name, summary: $summary, content: $content,
                group_id: $ns, namespace: $ns_stamped, {_SHARED_STAMPS},
                source: $source, source_confidence: $sc,
                valid_at: {self._instant_expression('valid_at')}, created_at: {self._instant_expression('now')}, last_accessed: {self._instant_expression('now')}
            }})
            SET n += $extra
            SET n.view_fence_generation = f.generation
            FOREACH (_ IN CASE WHEN $emb IS NULL THEN [] ELSE [1] END |
                SET n.name_embedding = {self._embedding_expression})
            FOREACH (o IN CASE WHEN old IS NULL THEN [] ELSE [old] END |
                SET n.supersedes = $old
                MERGE (n)-[:SUPERSEDES]->(o))
            """
            plan_params = {
                "uuid": new_uuid, "name": name[:300], "summary": summary[:1000],
                "content": (summary if content is None else content)[:1000],
                "ns": (namespace or ""), "ns_stamped": ns_stamped,
                "namespace_key": namespace_key, "operation_id": new_uuid, "key": key,
                "source": source, "sc": float(source_confidence),
                "valid_at": encode_instant(valid_at), "now": encode_instant(now),
                "extra": extra, "emb": name_embedding, "old": old_uuid,
            }
            self.neo4j.add_step(plan_query, plan_params, count_expression="1", required=1)
            return {"uuid": new_uuid, "view_key": key, "kind": kind,
                    "created": True, "superseded": current is not None,
                    "episodes_present": 0, "episodes_missing": 0,
                    "supporting_event_count": 0}
        if kind == "scalar_state":
            extra["ss_view_key_current"] = key
        # ATOMIC create-and-supersede (plan E, Phase 2). Creating the new current version and
        # marking the prior one noncurrent MUST be one statement: split into two execute() calls,
        # a crash between them left BOTH versions current, and fetch_metric_state's ORDER BY ...
        # LIMIT 1 then read the new one as a clean after-state -> the saga marked a two-current
        # graph COMMITTED. One statement closes that window.
        #
        # Two FOREACH-over-CASE guards instead of `WITH n WHERE ...`: a WHERE filters the row out
        # of the pipeline, which for a null embedding (every Metric) would drop `n` before the
        # supersede clause could run. FOREACH conditionally applies writes WITHOUT gating the row.
        old_uuid = current["uuid"] if current is not None else None
        # scalar_state ONLY: hand the current-key marker from the superseded node to the new one. The
        # OLD node's marker MUST be cleared BEFORE the new node is created carrying it: Neo4j enforces
        # property-uniqueness EAGERLY (at the write, not deferred to commit), so creating the new node
        # with ss_view_key_current while the old node still holds it trips the constraint mid-statement
        # -- deterministically breaking EVERY scalar supersession (proven on the live throwaway; see
        # plan menhir-scalar-view-supersession-dedup-race.md). Clearing old first means the key is never
        # held by two nodes at once. NULL/no-op for every other kind, so the shared write stays
        # byte-identical off the scalar path. Still ONE statement, so the crash-atomicity that made
        # create-and-supersede a single execute() is preserved (a mid-statement crash rolls back both).
        clear_current_key = "REMOVE o.ss_view_key_current" if kind == "scalar_state" else ""
        # #623: a turn's erasure locks only that turn's namespace fence, then strips the turn id
        # from the views naming it. A view in another namespace may store the id only while this
        # statement holds that fence too and sees the turn live; otherwise the id is dropped and
        # the record kept. Fences are locked in sorted key order, the order seal/release in
        # erasure_fence.py use. Tests: test_admission_audit_erasure_race_online.py.
        guard_prefix = carry = guard_set = guard_return = ""
        guard_params: dict[str, Any] = {}
        if guarded_turn_evidence_uuid:
            turn_keys = self._turn_fence_keys(guarded_turn_evidence_uuid)
            if turn_keys:
                guard_prefix = f"""
            CALL {{
                UNWIND $guard_fence_keys AS gk
                WITH gk ORDER BY gk
                MERGE (gf:EvidenceNamespaceFence {{namespace_key: gk}})
                ON CREATE SET gf.generation = 0, gf.created_at = datetime($now)
                SET gf.lock_nonce = $operation_id, gf.locked_at = datetime($now)
                RETURN count(gf) AS guard_fences_locked
            }}
            OPTIONAL MATCH (live_turn:TurnEvidence {{turn_id: $guarded_turn}})
            WITH collect(DISTINCT CASE WHEN live_turn IS NULL THEN null
                                  ELSE {silo_key_cypher("live_turn")} END) AS live_turn_keys
            WITH size(live_turn_keys) > 0
                 AND all(k IN live_turn_keys WHERE k IN $guard_turn_keys) AS turn_ref_live
            """
                carry = ", turn_ref_live"
                guard_set = (
                    "FOREACH (_ IN CASE WHEN turn_ref_live THEN [1] ELSE [] END |\n"
                    "                SET n.turn_evidence_uuid = $guarded_turn)"
                )
                guard_return = ", turn_ref_live AS turn_evidence_uuid_recorded"
                guard_params = {
                    "guard_fence_keys": sorted(set(turn_keys) | {namespace_key}),
                    "guard_turn_keys": turn_keys,
                    "guarded_turn": guarded_turn_evidence_uuid,
                }
        create_and_supersede = f"""{guard_prefix}
            MERGE (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
            ON CREATE SET f.generation = 0, f.created_at = {self._instant_expression('now')}
            SET f.lock_nonce = $operation_id, f.locked_at = {self._instant_expression('now')}
            WITH f{carry}
            OPTIONAL MATCH (actual:{label})
            WHERE (actual.view_key = $key OR actual.qs_key = $key)
              AND coalesce(actual.view_current, actual.qs_current, true)
            WITH f, actual{carry}
            WHERE ($old IS NULL AND actual IS NULL) OR actual.uuid = $old
            CALL {{
                UNWIND CASE WHEN size($eps) = 0 THEN [null] ELSE $eps END AS eid
                OPTIONAL MATCH (e)
                WHERE ((e:Episodic AND e.uuid = eid) OR
                       (e:TurnEvidence AND e.turn_id = eid))
                  AND {evidence_scope}
                  AND e.evidence_finalized = true
                  AND NOT coalesce(e.evidence_quarantined, false)
                WITH eid, [candidate IN collect(DISTINCT e)
                           WHERE candidate IS NOT NULL] AS candidates
                WITH collect({{eid: eid, candidates: candidates}}) AS resolved
                RETURN [row IN resolved WHERE size(row.candidates) = 1 |
                        head(row.candidates)] AS evidence,
                       size([row IN resolved WHERE size(row.candidates) = 1]) AS resolved_count
            }}
            WITH f, actual, evidence, resolved_count{carry}
            WHERE resolved_count = size($eps)
              AND all(e IN evidence WHERE
                  coalesce(e.evidence_generation, e.publication_generation) = f.generation)
            OPTIONAL MATCH (old:{label} {{uuid: $old}})
            FOREACH (o IN CASE WHEN old IS NULL THEN [] ELSE [old] END |
                SET o.view_current = false, o.qs_current = false, o.superseded_by = $uuid,
                    o.expired_at = {self._instant_expression('now')}, o.last_accessed = {self._instant_expression('now')}
                {clear_current_key})
            WITH f, old, evidence{carry}
            CREATE (n:{label} {{
                uuid: $uuid, name: $name, summary: $summary, content: $content,
                group_id: $ns, namespace: $ns_stamped, {_SHARED_STAMPS},
                source: $source, source_confidence: $sc,
                valid_at: {self._instant_expression('valid_at')}, created_at: {self._instant_expression('now')}, last_accessed: {self._instant_expression('now')}
            }})
            SET n += $extra
            SET n.view_fence_generation = f.generation
            {guard_set}
            FOREACH (_ IN CASE WHEN $emb IS NULL THEN [] ELSE [1] END |
                SET n.name_embedding = {self._embedding_expression})
            FOREACH (o IN CASE WHEN old IS NULL THEN [] ELSE [old] END |
                SET n.supersedes = $old
                MERGE (n)-[:SUPERSEDES]->(o))
            FOREACH (e IN evidence | MERGE (e)-[:MENTIONS]->(n))
            RETURN n.uuid AS uuid{guard_return}
            """
        params = {"uuid": new_uuid, "name": name[:300], "summary": summary[:1000],
                  "content": (summary if content is None else content)[:1000],
                  "ns": (namespace or ""), "ns_stamped": ns_stamped,
                  "namespace_key": namespace_key, **tenant_scope_params(namespace_key),
                  "operation_id": new_uuid, "key": key, "eps": eps,
                  "source": source, "sc": float(source_confidence),
                  "valid_at": valid_at, "now": now, "extra": extra, "emb": name_embedding,
                  "old": old_uuid, **guard_params}
        if kind == "scalar_state":
            try:
                write_rows = self._execute_view_mutation(create_and_supersede, params)
            except _Neo4jConstraintError:
                # A genuinely CONCURRENT writer won the current-key for this slot between our read and
                # CREATE. Our node rolled back; converge on the committed winner instead of forking a
                # duplicate current View. Now that old's marker is cleared BEFORE the new node takes it
                # (see above), single-writer supersession never reaches here, so this is the real
                # concurrent case: the winner was written by a peer folding the SAME committed log, so
                # it carries the value we intended -> a safe deduped no-op.
                winner = self._current_by_key(key, view_class=view_class)
                if winner is not None:
                    winner_sig = winner.get("sig")
                    # GUARDRAIL (plan): a dedup that lands on a value OTHER than the one we intended is a
                    # LOST supersession, not a benign no-op. It must be loud, never silent. (Expected to
                    # be unreachable after the ordering fix; kept as defense in depth.)
                    if str(winner_sig) != str(sig):
                        logger.warning(
                            "scalar_state View dedup converged on a STALE winner for key=%s: "
                            "intended sig=%s but winner sig=%s (lost supersession)", key, sig, winner_sig)
                    else:
                        logger.info(
                            "scalar_state View write deduped on concurrent create for key=%s; "
                            "converging on winner=%s", key, winner.get("uuid"))
                    return {"uuid": winner["uuid"], "view_key": key, "kind": kind,
                            "created": False, "superseded": False, "deduped": True,
                            "winner_sig": winner_sig}
                raise
        else:
            write_rows = self._execute_view_mutation(create_and_supersede, params)
        if not write_rows:
            reason = self._diagnose_refusal(
                label=label, key=key, old_uuid=old_uuid, eps=eps,
                namespace_key=namespace_key, evidence_scope=evidence_scope,
            )
            # With no declared contributors the evidence gates pass trivially, so the
            # compare-and-set is the only way to lose the row, even if the diagnosis read failed.
            if not eps or reason.startswith(_LOST_UPDATE_PREFIX):
                raise ViewWriteConflict(reason)
            raise ValueError(reason)
        result = {"uuid": new_uuid, "view_key": key, "kind": kind,
                  "created": True, "superseded": current is not None,
                  "episodes_present": len(eps), "episodes_missing": 0,
                  "supporting_event_count": len(eps)}
        if guarded_turn_evidence_uuid:
            result["turn_evidence_uuid_recorded"] = bool(
                write_rows[0].get("turn_evidence_uuid_recorded", False))
        return result

    def _turn_fence_keys(self, turn_id: str) -> list[str]:
        """Sorted silo keys of every :TurnEvidence with this turn_id (#623)."""
        from menhir.domain.namespace import silo_key_cypher

        rows = self.neo4j.execute(
            "MATCH (t:TurnEvidence {turn_id: $turn}) "
            f"RETURN DISTINCT {silo_key_cypher('t')} AS k",
            {"turn": turn_id},
        )
        return sorted({str(r["k"]) for r in rows if r.get("k")})

    def _diagnose_refusal(
        self, *, label: str, key: str, old_uuid: str | None, eps: list[str],
        namespace_key: str, evidence_scope: str,
    ) -> str:
        """Explain WHICH gate refused the write in `create_and_supersede`.

        That statement drops its row for three independent reasons, and every one of them used to
        surface as the same "must resolve to live evidence" string:

          1. the compare-and-set on the current version (`actual.uuid = $old`) -- a CONCURRENT
             writer superseded the version we read. Nothing to do with evidence at all.
          2. contributor resolution -- an eid that is missing, out-of-tenant, unfinalized,
             quarantined, or ambiguous (>1 candidate).
          3. fence-generation equality -- the evidence is live but was stamped by a DIFFERENT
             namespace fence, or by this one before a purge bumped it.

        Misreporting (1) and (3) as (2) sent a real investigation down a race-condition path for a
        deterministic cross-tenant bug. This is best-effort and READ-ONLY: the write already failed,
        so a diagnosis that itself errors must never mask the refusal.
        """
        from menhir.domain.namespace import tenant_scope_params

        generic = ("FACT View write refused: every declared contributor UUID must resolve to live "
                   ":Episodic or :TurnEvidence evidence")
        try:
            rows = self._execute_view_mutation(
                f"""
                OPTIONAL MATCH (actual:{label})
                WHERE (actual.view_key = $key OR actual.qs_key = $key)
                  AND coalesce(actual.view_current, actual.qs_current, true)
                WITH collect(actual.uuid) AS actual_uuids
                OPTIONAL MATCH (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
                WITH actual_uuids, f.generation AS fence_generation
                CALL {{
                    UNWIND $eps AS eid
                    OPTIONAL MATCH (e)
                    WHERE (e:Episodic AND e.uuid = eid) OR (e:TurnEvidence AND e.turn_id = eid)
                    WITH eid, [c IN collect(CASE WHEN e IS NULL THEN null ELSE {{
                            in_tenant: ({evidence_scope}),
                            finalized: coalesce(e.evidence_finalized, false),
                            quarantined: coalesce(e.evidence_quarantined, false),
                            generation: coalesce(e.evidence_generation, e.publication_generation)
                        }} END) WHERE c IS NOT NULL] AS found
                    RETURN collect({{eid: eid, found: found}}) AS probes
                }}
                RETURN actual_uuids, fence_generation, probes
                """,
                {"key": key, "namespace_key": namespace_key, "eps": eps,
                 **tenant_scope_params(namespace_key)},
            )
        except Exception:  # noqa: BLE001 - diagnosis is best-effort; never mask the refusal
            logger.debug("View refusal diagnosis failed for key=%s", key, exc_info=True)
            return generic
        if not rows:
            return generic

        row = rows[0]
        actual_uuids = [u for u in (row.get("actual_uuids") or []) if u is not None]
        fence_generation = row.get("fence_generation")
        probes = row.get("probes") or []
        observed = actual_uuids[0] if actual_uuids else None

        # (1) CAS: the current version is not the one we based this write on.
        if observed != old_uuid:
            return (
                f"{_LOST_UPDATE_PREFIX} on view_key={key}. Expected the current version to "
                f"be {old_uuid!r} but found {observed!r} -- a concurrent writer superseded it between "
                f"our read and our write. This is NOT an evidence problem; retry from a fresh read."
            )

        # (2) contributor resolution, per declared uuid.
        problems: list[str] = []
        live: list[Any] = []
        for probe in probes:
            eid = probe.get("eid")
            found = probe.get("found") or []
            if not found:
                problems.append(f"{eid}: no :Episodic/:TurnEvidence node with that id exists")
                continue
            in_tenant = [c for c in found if c.get("in_tenant")]
            if not in_tenant:
                problems.append(
                    f"{eid}: exists but belongs to a DIFFERENT tenant than this View "
                    f"(namespace_key={namespace_key!r}); cross-tenant evidence never resolves"
                )
                continue
            usable = [c for c in in_tenant
                      if c.get("finalized") and not c.get("quarantined")]
            if not usable:
                states = ", ".join(
                    f"finalized={bool(c.get('finalized'))}/quarantined={bool(c.get('quarantined'))}"
                    for c in in_tenant
                )
                problems.append(f"{eid}: in-tenant but not usable evidence ({states})")
                continue
            if len(usable) > 1:
                problems.append(f"{eid}: AMBIGUOUS -- {len(usable)} live candidates share that id")
                continue
            live.append(usable[0])
        if problems:
            return ("FACT View write refused: declared contributor UUIDs did not resolve to live "
                    ":Episodic or :TurnEvidence evidence -- " + "; ".join(problems))

        # (3) fence generation: resolved, live, in-tenant, but stamped by another generation.
        stale = [c for c in live if c.get("generation") != fence_generation]
        if stale:
            gens = sorted({c.get("generation") for c in stale})
            return (
                f"View write refused: FENCE GENERATION mismatch on namespace_key={namespace_key!r}. "
                f"All contributors resolved live, but {len(stale)} carry evidence_generation {gens} "
                f"while that namespace's fence is at generation {fence_generation}. The evidence was "
                f"stamped by a different fence (cross-namespace contributor) or predates a purge."
            )
        return generic

    def _link_episodes(
        self, node_uuid: str, episode_uuids: list[str], now: str,
        *, view_class: ViewClass = ViewClass.FACT,
    ) -> dict[str, Any]:
        """Provenance: (evidence)-[:MENTIONS]->(view) for each contributing source.

        Reports which episodes were actually PRESENT and which were MISSING instead of silently
        no-opping (plan D3). The old query inner-MATCHed the episodes, so a fact whose episodes had
        already been reaped got zero MENTIONS and zero signal about it -- the exact way prod facts
        ended up claiming supporting events they could not point at. Both legacy ``:Episodic`` and
        production ``:TurnEvidence`` inputs are evidence anchors.

        Only FACT views carry MENTIONS; METRIC nodes never do (the _write_version guard forbids
        passing episodes for METRIC), so this is a no-op there.
        """
        if not episode_uuids:
            return {"episodes_present": 0, "episodes_missing": 0}
        label = _label_for(view_class)
        rows = self._execute(
            f"""
            MATCH (n:{label} {{uuid:$u}})
            UNWIND $eps AS eid
            OPTIONAL MATCH (ep:Episodic {{uuid: eid}})
            OPTIONAL MATCH (te:TurnEvidence {{turn_id: eid}})
            WITH n, coalesce(ep, te) AS e
            FOREACH (_ IN CASE WHEN e IS NULL THEN [] ELSE [1] END |
                MERGE (e)-[:MENTIONS]->(n))
            RETURN collect(coalesce(e.uuid, e.turn_id)) AS present
            """,
            {"u": node_uuid, "eps": episode_uuids},
        )
        present = {str(u) for u in (dict(rows[0]).get("present") or [])} if rows else set()
        missing = [u for u in episode_uuids if u not in present]
        _log_missing_episodes(node_uuid, episode_uuids, missing)
        return {"episodes_present": len(present), "episodes_missing": len(missing)}

    def _refresh_fact_provenance(
        self, node_uuid: str, episode_uuids: list[str], now: str, *,
        summary_template: str | None, refresh_props: dict[str, Any] | None,
        namespace: str | None,
    ) -> dict[str, Any]:
        """Unchanged-value provenance refresh for a FACT (plan D2), in ONE Neo4j operation.

        Unions the stored `episode_uuids` with the incoming ones, sorts and deduplicates the union,
        rewrites `supporting_event_count` and the count-bearing summary/content, MERGEs MENTIONS for
        the episodes that exist, and returns the present/missing split -- while leaving `view_value`,
        `view_sig`, `valid_at`, the node UUID, and currentness untouched.

        The union happens INSIDE Cypher, never as a Python read-modify-write: two concurrent
        refreshes of the same fact would otherwise each read the same base list and the second would
        clobber the first's UUIDs. `collect(DISTINCT ...)` after an `ORDER BY` gives the sorted dedup
        server-side; the count is substituted into the summary template in the same statement, so the
        stored count and the quoted count cannot disagree even transiently.

        CONCURRENCY: being one statement is NOT sufficient. Neo4j is read-committed and does not
        protect against lost updates -- the write lock is taken at the `SET`, but the property read
        happens upstream in the `UNWIND`, so two concurrent refreshes could both read the same base
        list, serialize at the SET, and have the second commit a union missing the first's UUIDs.
        The leading `SET n.last_accessed = datetime($now)` exists to take the node's exclusive write lock
        BEFORE `episode_uuids` is read (Neo4j's documented explicit-locking pattern). A concurrent
        refresh then blocks there, and once it proceeds its read sees the other's committed list. It
        writes `last_accessed`, which this statement sets anyway, so the lock costs no extra property.
        """
        from menhir.domain.namespace import (
            normalize_namespace,
            tenant_scope_cypher,
            tenant_scope_params,
        )

        namespace_key = normalize_namespace(namespace)
        rows = self._execute(
            f"""
            MERGE (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
            ON CREATE SET f.generation = 0, f.created_at = {self._instant_expression('now')}
            SET f.lock_nonce = $operation_id, f.locked_at = {self._instant_expression('now')}
            WITH f
            MATCH (n:Entity {{uuid:$u}})
            WHERE coalesce(n.view_current, n.qs_current, true)
              AND NOT coalesce(n.retired, false)
            OPTIONAL MATCH (old_evidence)-[:MENTIONS]->(n)
            WHERE old_evidence:Episodic OR old_evidence:TurnEvidence
            WITH f, n, collect(DISTINCT coalesce(old_evidence.uuid,
                                                 old_evidence.turn_id)) AS old_mentions
            WHERE size(old_mentions) = size(coalesce(n.episode_uuids, []))
              AND all(eid IN old_mentions WHERE eid IN coalesce(n.episode_uuids, []))
            CALL {{
                WITH n
                WITH n, (coalesce(n.episode_uuids, []) + $eps) AS all_eids
                UNWIND CASE WHEN size(all_eids) = 0 THEN [null] ELSE all_eids END AS eid
                WITH DISTINCT n, eid
                OPTIONAL MATCH (e)
                WHERE ((e:Episodic AND e.uuid = eid) OR
                       (e:TurnEvidence AND e.turn_id = eid))
                  AND """ + tenant_scope_cypher("e") + f"""
                  AND e.evidence_finalized = true
                  AND NOT coalesce(e.evidence_quarantined, false)
                WITH eid, [candidate IN collect(DISTINCT e)
                           WHERE candidate IS NOT NULL] AS candidates
                WITH collect({{eid: eid, candidates: candidates}}) AS resolved
                RETURN [row IN resolved WHERE size(row.candidates) = 1 |
                        head(row.candidates)] AS evidence,
                       [row IN resolved | row.eid] AS requested,
                       size([row IN resolved WHERE size(row.candidates) = 1]) AS resolved_count
            }}
            WITH f, n, evidence, requested, resolved_count
            WHERE resolved_count = size(requested)
              AND all(e IN evidence WHERE
                  coalesce(e.evidence_generation, e.publication_generation) = f.generation)
            SET n.last_accessed = {self._instant_expression('now')}, n.view_fence_generation = f.generation
            WITH n, (coalesce(n.episode_uuids, []) + $eps) AS all_eids
            UNWIND CASE WHEN size(all_eids) = 0 THEN [null] ELSE all_eids END AS eid
            WITH n, eid ORDER BY eid
            WITH n, collect(DISTINCT eid) AS uuids
            SET n.episode_uuids = uuids,
                n.supporting_event_count = size(uuids),
                n.summary = CASE WHEN $tpl IS NULL THEN n.summary
                                 ELSE replace($tpl, $token, toString(size(uuids))) END,
                n.content = CASE WHEN $tpl IS NULL THEN n.content
                                 ELSE replace($tpl, $token, toString(size(uuids))) END
            SET n += $refresh
            WITH n, uuids
            CALL {{
                WITH n, uuids
                UNWIND CASE WHEN size(uuids) = 0 THEN [null] ELSE uuids END AS eid
                OPTIONAL MATCH (ep:Episodic {{uuid: eid}})
                OPTIONAL MATCH (te:TurnEvidence {{turn_id: eid}})
                WITH n, coalesce(ep, te) AS e
                FOREACH (_ IN CASE WHEN e IS NULL THEN [] ELSE [1] END |
                    MERGE (e)-[:MENTIONS]->(n))
                RETURN [uuid IN collect(coalesce(e.uuid, e.turn_id))
                        WHERE uuid IS NOT NULL] AS present
            }}
            RETURN uuids AS stored, present
            """,
            {"u": node_uuid, "eps": episode_uuids, "now": now, "token": _COUNT_TOKEN,
             "namespace_key": namespace_key,
             "operation_id": f"refresh:{node_uuid}:{now}",
             "tpl": summary_template, "refresh": dict(refresh_props or {}),
             **tenant_scope_params(namespace_key)},
        )
        if not rows:
            # Zero rows means ONE of four gates above refused, and the write statement cannot
            # say which. Ask read-only, then name it (issue #94; same shape as 68fa2ec8 for the
            # admission path). A refusal that names no gate is a swallow with extra steps.
            detail = self._diagnose_fact_provenance_refusal(node_uuid, episode_uuids, namespace_key)
            raise ValueError(
                "FACT View provenance refresh refused: every stored contributor UUID must resolve "
                f"to live :Episodic or :TurnEvidence evidence; {detail}"
            )
        row = dict(rows[0])
        stored = [str(u) for u in (row.get("stored") or [])]
        present = {str(u) for u in (row.get("present") or [])}
        missing = [u for u in stored if u not in present]
        _log_missing_episodes(node_uuid, stored, missing)
        return {"episodes_present": len(present), "episodes_missing": len(missing),
                "supporting_event_count": len(stored)}

    def _diagnose_fact_provenance_refusal(
        self, node_uuid: str, episode_uuids: list[str], namespace_key: str,
    ) -> str:
        """Read-only: report which of the refresh statement's gates refused, and why.

        Mirrors the gates in `_refresh_fact_provenance` one by one -- node/current/retired, the
        old-MENTIONS parity check, and per-contributor resolution (exists, in tenant scope,
        finalized, not quarantined, exactly one candidate, generation matches the fence). Any
        error while diagnosing is reported inside the string rather than raised, so the original
        refusal is never replaced by a diagnostics failure.
        """
        from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params

        try:
            rows = self._execute(
                """
                OPTIONAL MATCH (f:EvidenceNamespaceFence {namespace_key: $namespace_key})
                OPTIONAL MATCH (n:Entity {uuid: $u})
                OPTIONAL MATCH (old_evidence)-[:MENTIONS]->(n)
                WHERE old_evidence:Episodic OR old_evidence:TurnEvidence
                WITH f, n, collect(DISTINCT coalesce(old_evidence.uuid, old_evidence.turn_id)) AS old_mentions
                UNWIND CASE WHEN size($eps) = 0 THEN [null] ELSE $eps END AS eid
                OPTIONAL MATCH (e)
                WHERE ((e:Episodic AND e.uuid = eid) OR (e:TurnEvidence AND e.turn_id = eid))
                WITH f, n, old_mentions, eid, collect(e) AS any_match,
                     [c IN collect(e) WHERE """ + tenant_scope_cypher("c") + """] AS in_scope
                RETURN
                  f IS NOT NULL AS fence_exists,
                  f.generation AS fence_generation,
                  n IS NOT NULL AS node_exists,
                  coalesce(n.view_current, n.qs_current, true) AS node_current,
                  coalesce(n.retired, false) AS node_retired,
                  n.episode_uuids AS stored_eps,
                  old_mentions,
                  collect({
                    eid: eid,
                    any_match: size(any_match),
                    in_scope: size(in_scope),
                    finalized: [c IN in_scope | coalesce(c.evidence_finalized, false)],
                    quarantined: [c IN in_scope | coalesce(c.evidence_quarantined, false)],
                    generation: [c IN in_scope | coalesce(c.evidence_generation, c.publication_generation)],
                    labels: [c IN any_match | labels(c)]
                  }) AS contributors
                """,
                {"u": node_uuid, "eps": list(episode_uuids), "namespace_key": namespace_key,
                 **tenant_scope_params(namespace_key)},
            )
        except Exception as exc:  # noqa: BLE001 - diagnostics must not replace the refusal
            return f"diagnosis unavailable ({type(exc).__name__}: {exc})"
        if not rows:
            return "diagnosis returned no rows"
        r = dict(rows[0])
        stored = list(r.get("stored_eps") or [])
        old = list(r.get("old_mentions") or [])
        parity = len(old) == len(stored) and all(x in stored for x in old)
        parts = [
            f"node_uuid={node_uuid}",
            f"namespace_key={namespace_key}",
            f"fence_exists={r.get('fence_exists')} fence_generation={r.get('fence_generation')}",
            f"node_exists={r.get('node_exists')} current={r.get('node_current')} retired={r.get('node_retired')}",
            f"old_mentions_parity={parity} stored_eps={stored} old_mentions={old}",
            f"requested_eps={list(episode_uuids)}",
        ]
        for c in r.get("contributors") or []:
            parts.append(
                f"contributor eid={c.get('eid')} any_match={c.get('any_match')} "
                f"in_scope={c.get('in_scope')} labels={c.get('labels')} "
                f"finalized={c.get('finalized')} quarantined={c.get('quarantined')} "
                f"generation={c.get('generation')}"
            )
        return " | ".join(parts)

    def _replace_fact_provenance(
        self, node_uuid: str, episode_uuids: list[str], now: str, *,
        summary_template: str | None, refresh_props: dict[str, Any] | None,
        namespace: str | None,
    ) -> dict[str, Any]:
        """Unchanged-signature provenance REPLACEMENT for an authoritative rebuild, in ONE Neo4j
        operation. Unlike `_refresh_fact_provenance` (which UNIONS), this sets `episode_uuids` to
        EXACTLY the incoming contributor set, `supporting_event_count` to that length, prunes
        MENTIONS from episodes no longer in the set, and merges MENTIONS for the new set — because a
        full rebuild replaces the projection, a contributor episode that dropped out must not linger.
        `refresh_props` carries the full re-rendered projection (surface + ss_* + audit). Existing
        fact/counter consumers are untouched: they never pass replace_provenance, so they keep union.

        The leading `SET n.last_accessed` takes the node's write lock before provenance is rewritten
        (same explicit-locking pattern as the union path). Handles an EMPTY set: prune all MENTIONS,
        store []."""
        from menhir.domain.namespace import (
            normalize_namespace,
            tenant_scope_cypher,
            tenant_scope_params,
        )

        namespace_key = normalize_namespace(namespace)
        rows = self._execute(
            f"""
            MERGE (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
            ON CREATE SET f.generation = 0, f.created_at = {self._instant_expression('now')}
            SET f.lock_nonce = $operation_id, f.locked_at = {self._instant_expression('now')}
            WITH f
            MATCH (n:Entity {{uuid:$u}})
            WHERE coalesce(n.view_current, n.qs_current, true)
              AND NOT coalesce(n.retired, false)
            OPTIONAL MATCH (old_evidence)-[:MENTIONS]->(n)
            WHERE old_evidence:Episodic OR old_evidence:TurnEvidence
            WITH f, n, collect(DISTINCT coalesce(old_evidence.uuid,
                                                 old_evidence.turn_id)) AS old_mentions
            WHERE size(old_mentions) = size(coalesce(n.episode_uuids, []))
              AND all(eid IN old_mentions WHERE eid IN coalesce(n.episode_uuids, []))
            CALL {{
                WITH n
                UNWIND CASE WHEN size($eps) = 0 THEN [null] ELSE $eps END AS eid
                OPTIONAL MATCH (e)
                WHERE ((e:Episodic AND e.uuid = eid) OR
                       (e:TurnEvidence AND e.turn_id = eid))
                  AND """ + tenant_scope_cypher("e") + f"""
                  AND e.evidence_finalized = true
                  AND NOT coalesce(e.evidence_quarantined, false)
                WITH eid, [candidate IN collect(DISTINCT e)
                           WHERE candidate IS NOT NULL] AS candidates
                WITH collect({{eid: eid, candidates: candidates}}) AS resolved
                RETURN [row IN resolved WHERE size(row.candidates) = 1 |
                        head(row.candidates)] AS evidence,
                       size([row IN resolved WHERE size(row.candidates) = 1]) AS resolved_count
            }}
            WITH f, n, evidence, resolved_count
            WHERE resolved_count = size($eps)
              AND all(e IN evidence WHERE
                  coalesce(e.evidence_generation, e.publication_generation) = f.generation)
            SET n.last_accessed = {self._instant_expression('now')},
                n.view_fence_generation = f.generation,
                n.episode_uuids = $eps,
                n.supporting_event_count = size($eps),
                n.summary = CASE WHEN $tpl IS NULL THEN n.summary
                                 ELSE replace($tpl, $token, toString(size($eps))) END,
                n.content = CASE WHEN $tpl IS NULL THEN n.content
                                 ELSE replace($tpl, $token, toString(size($eps))) END
            SET n += $refresh
            WITH n
            CALL {{
                WITH n
                OPTIONAL MATCH (old)-[m:MENTIONS]->(n)
                WHERE NOT coalesce(old.uuid, old.turn_id) IN $eps
                  AND (old:Episodic OR old:TurnEvidence)
                DELETE m
                RETURN count(*) AS pruned
            }}
            WITH n
            CALL {{
                WITH n
                UNWIND CASE WHEN size($eps) = 0 THEN [null] ELSE $eps END AS eid
                OPTIONAL MATCH (ep:Episodic {{uuid: eid}})
                OPTIONAL MATCH (te:TurnEvidence {{turn_id: eid}})
                WITH n, coalesce(ep, te) AS e
                FOREACH (_ IN CASE WHEN e IS NULL THEN [] ELSE [1] END |
                    MERGE (e)-[:MENTIONS]->(n))
                RETURN [uuid IN collect(coalesce(e.uuid, e.turn_id))
                        WHERE uuid IS NOT NULL] AS present
            }}
            RETURN present
            """,
            {"u": node_uuid, "eps": episode_uuids, "now": now, "token": _COUNT_TOKEN,
             "namespace_key": namespace_key,
             "operation_id": f"replace:{node_uuid}:{now}",
             "tpl": summary_template, "refresh": dict(refresh_props or {}),
             **tenant_scope_params(namespace_key)},
        )
        if not rows:
            raise ValueError(
                "FACT View authoritative rebuild refused: every declared contributor UUID must "
                "resolve to live :Episodic or :TurnEvidence evidence"
            )
        present = {str(u) for u in (dict(rows[0]).get("present") or [])} if rows else set()
        missing = [u for u in episode_uuids if u not in present]
        _log_missing_episodes(node_uuid, episode_uuids, missing)
        return {"episodes_present": len(present), "episodes_missing": len(missing),
                "supporting_event_count": len(episode_uuids)}
