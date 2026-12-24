"""Typed-assertion writes, contributor queries, and suppression provenance."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Callable

from menhir.domain.assertion_operations import SETS_VALUE_OPS_CYPHER
from menhir.domain.namespace import (
    TenancyScheme,
    normalize_namespace,
    same_memory_scope_cypher,
    same_memory_scope_params,
    silo_key_cypher,
    tenant_scope_cypher,
    tenant_scope_params,
    verified_memory_scope_cypher,
)
from menhir.domain.retirement_marker import stored_memory_retired_cypher
from menhir.domain.typed_assertion import (
    TypedAssertion,
)
from menhir.infrastructure.cypher_dialect import CypherDialect, dialect_for
from menhir.infrastructure.erasure_fence import fence_lock_cypher
from menhir.infrastructure.erasure_fence_cypher import (
    fence_idle_cypher,
    fence_idle_match_cypher,
    fence_key_cypher,
)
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
    scalar_view_visible,
)
from menhir.infrastructure.publish_fence import CopyFenced, execute_copy_fenced
from menhir.infrastructure.typed_assertion_models import (
    _RECORD_CYPHER,
    _record_cypher,
)


from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant, repair_key_expression

_SYNTHETIC_CONTRIBUTOR_SCAN_CAP = 50


def _written_row(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """The record statement's row. Only its ErasureMarker check on the source can match nothing."""
    if not rows:
        raise CopyFenced("source_marked")
    return dict(rows[0])


def _synthetic_contributor_sample(assertion_ids: list[str]) -> tuple[list[str], bool]:
    """Take at most one more distinct ID than the proof budget, without copying long histories."""
    ordered_ids: dict[str, None] = {}
    for assertion_id in assertion_ids:
        if assertion_id:
            ordered_ids[str(assertion_id)] = None
        if len(ordered_ids) > _SYNTHETIC_CONTRIBUTOR_SCAN_CAP:
            return list(ordered_ids)[:_SYNTHETIC_CONTRIBUTOR_SCAN_CAP], False
    return list(ordered_ids), True


def _suppression_source_ids(dialect: CypherDialect) -> str:
    """Turn each visible ``(epi, n)`` into ``(n, source_id, by_turn)``: the ids that name its source.

    ``by_turn`` says the id is the user turn's, not that of the episode that mentions ``n``. Each
    episode is resolved once, however many memories it mentions.
    The assertion's own gate checks the turn's ErasureMarker, which is keyed on the same id.
    Nullable ids are projected to scalars first; Falkor may read a property of an absent node.
    """
    receipt_scope = same_memory_scope_cypher("epi", "q", dialect=dialect)
    turn_scope = same_memory_scope_cypher(
        "epi", "t", dialect=dialect, right_scheme=TenancyScheme.NAMESPACE_PROPERTY,
    )
    return f"""
            WITH epi, collect(DISTINCT n) AS mentioned
            OPTIONAL MATCH (q:Episodic)
            WHERE q.resolved_episode_uuid = epi.uuid AND q.evidence_projection_of IS NOT NULL
              AND {receipt_scope} AND {scalar_episode_visible("q")}
            WITH epi, mentioned, q.uuid AS receipt_uuid, q.evidence_projection_of AS receipt_turn_id
            OPTIONAL MATCH (_receipt_marker:ErasureMarker)
            WHERE _receipt_marker.subject_uuid = receipt_uuid
            WITH epi, mentioned, coalesce(epi.evidence_projection_of,
                 CASE WHEN _receipt_marker IS NULL THEN receipt_turn_id END) AS turn_id
            OPTIONAL MATCH (t:TurnEvidence)
            WHERE t.turn_id = turn_id AND {turn_scope} AND {scalar_row_visible("t")}
              AND NOT {stored_memory_retired_cypher("t")}
            WITH mentioned, epi.uuid AS episode_id, t.turn_id AS live_turn_id
            UNWIND mentioned AS n
            UNWIND [episode_id, live_turn_id] AS source_id
            WITH DISTINCT n, source_id, source_id <> episode_id AS by_turn
            WHERE source_id IS NOT NULL
            """


def _canonical_namespace_allowlist(namespaces: list[str] | None) -> list[str] | None:
    if namespaces is None:
        return None
    return list(dict.fromkeys(normalize_namespace(namespace) for namespace in namespaces))


def _structural_suppression_anchor(assertion: str) -> str:
    """An eligible stored setter for the same slot as candidate assertion ``c``."""
    return f"""
        {tenant_scope_cypher(assertion, scheme=TenancyScheme.NAMESPACE_PROPERTY)}
        AND NOT coalesce({assertion}.binding_pending, false)
        AND NOT coalesce({assertion}.activation_pending, false)
        AND NOT coalesce({assertion}.superseded, false)
        AND {assertion}.operation IN {SETS_VALUE_OPS_CYPHER}
        AND {assertion}.subject_uuid = c.subject_uuid AND {assertion}.attribute = c.attribute
        AND coalesce({assertion}.scope, '') = coalesce(c.scope, '')
        AND {assertion}.value_kind = c.value_kind AND coalesce({assertion}.unit, '') = coalesce(c.unit, '')
    """


#: What a replaced-value read returns about assertion ``c`` once `replaced_value_match_cypher` matched it.
REPLACED_VALUE_FIELDS = """
    c.subject_uuid AS subject_uuid,
    coalesce(c.subject_display, '') AS subject_display,
    coalesce(c.stated_span, '') AS stale_span,
    c.attribute AS attribute, coalesce(c.scope, '') AS scope,
    c.value_kind AS value_kind, coalesce(c.unit, '') AS unit,
    lv AS view_value, lva AS view_valid_at, lt AS evidence_tier,
    true AS view_current, (view_count = 1) AS is_sole_current,
    current_value, current_display, current_valid_at, current_basis,
    c.value_json AS stale_value, toString(c.valid_at) AS stale_valid_at
"""


def replaced_value_match_cypher(dialect: CypherDialect, *, carry: str, only_later: bool = False) -> str:
    """Keep assertion ``c`` only while its slot has one readable current View and one latest setter.

    ``carry`` is the caller's own variable, kept beside ``c``. See `suppressible_provenance` for why.
    ``only_later`` drops a ``c`` that the View itself was built from before the latest setter is looked
    up, which reads every value stated about the subject.
    """
    later = "AND current_valid_at <> toString(c.valid_at)" if only_later else ""
    return f"""
            CALL {{
                WITH c
                MATCH (v:Entity {{view_kind: 'scalar_state',
                                 view_subject_uuid: c.subject_uuid}})
                WHERE {tenant_scope_cypher("v", scheme=TenancyScheme.GRAPHITI_GROUP)}
                  AND {verified_memory_scope_cypher("v")}
                  AND v.ss_attribute = c.attribute
                  AND coalesce(v.ss_scope, '') = coalesce(c.scope, '')
                  AND v.ss_kind = c.value_kind
                  AND coalesce(v.ss_unit, '') = coalesce(c.unit, '')
                  AND coalesce(v.view_current, true)
                {scalar_erasure_lookups("v")}
                RETURN count(DISTINCT v) AS view_count,
                       count(DISTINCT CASE WHEN {scalar_view_visible("v")} AND {SCALAR_ERASURE_CLEAR}
                                           THEN v END) AS eligible_view_count,
                       max(v.ss_value) AS current_value, max(v.ss_display) AS current_display,
                       max(toString(v.valid_at)) AS current_valid_at,
                       max(v['scalar_basis']) AS current_basis
            }}
            WITH {carry}, c, view_count, eligible_view_count,
                 current_value, current_display, current_valid_at, current_basis
            WHERE view_count = 1 AND eligible_view_count = 1 {later}
            CALL {{
                WITH c
                CALL {{
                    WITH c
                    MATCH (a:TypedAssertion)
                    WHERE {_structural_suppression_anchor("a")}
                    {scalar_effective_by_cutoff(dialect, bindings="c, a")}
                    WITH a ORDER BY a.valid_at DESC, coalesce(toString(a.learned_at), '') DESC,
                            coalesce(a.assertion_id, '') DESC LIMIT 1
                    RETURN collect(a) AS selected_anchors
                }}
                // Freeze the one structurally ranked winner before applying visibility.
                // A property filter must not be pushed into the ranking on either engine.
                WITH c, selected_anchors[0] AS a
                WHERE a IS NOT NULL AND {scalar_assertion_visible("a")}
                {scalar_assertion_erasure_gate("a", "c, a")}
                {scalar_source_lookup(dialect)}
                WITH c, a, turn, episode
                WHERE a.value_json IS NOT NULL AND (turn IS NOT NULL OR episode IS NOT NULL)
                CALL {{
                    WITH c, a
                    MATCH (peer:TypedAssertion)
                    WHERE {_structural_suppression_anchor("peer")}
                      AND peer.valid_at = a.valid_at
                      AND (peer.value_json IS NULL OR peer.value_json <> a.value_json)
                    WITH peer LIMIT 1
                    RETURN count(peer) AS conflicting_peers
                }}
                WITH a, conflicting_peers WHERE conflicting_peers = 0
                RETURN a.value_json AS lv, toString(a.valid_at) AS lva,
                       coalesce(a.evidence_tier, '') AS lt
            }}
            """


class TypedAssertionWriteMixin:
    """Write and query durable `:TypedAssertion` nodes. Direct Neo4j CRUD, no View writes."""

    def __init__(self, neo4j: Any) -> None:
        self._neo4j = neo4j

    def _instant_expression(self, parameter: str | None = None) -> str:
        if isinstance(self._neo4j, FalkorLiteRepository):
            return "$" + (parameter or "assertion_now")
        return "datetime($" + parameter + ")" if parameter else "datetime()"

    def _execute(self, query: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        if not isinstance(self._neo4j, FalkorLiteRepository):
            return self._neo4j.execute(query, *args, **kwargs)
        params = dict((args[0] if args else kwargs.get("params")) or {})
        params["assertion_now"] = encode_instant(datetime.now(UTC))
        for name in ("as_of", "at"):
            if params.get(name) is not None:
                params[name] = encode_instant(params[name])
        if args:
            return self._neo4j.execute(query, params, *args[1:], **kwargs)
        return self._neo4j.execute(query, **{**kwargs, "params": params})

    # ---- write -------------------------------------------------------------------------------

    def record_assertion(self, assertion: TypedAssertion, *, read_epoch: int) -> dict[str, Any]:
        """Persist one assertion in ONE atomic statement (head lock + supersede + provenance).
        Returns {assertion_id, created, superseded_prior, binding_pending}.

        The statement runs under the write admission (:func:`execute_copy_fenced`, ADR 0028):
        ``read_epoch`` is the namespace epoch read before the source text. Raises ``CopyFenced``
        and writes nothing when an erase forbids the write. The source (an Episodic uuid or a
        turn_id) must carry no ErasureMarker. The subject is not checked for one: the self entity
        is recreated under its old uuid, whose marker is permanent.

        The head is the ATOMIC lock, MERGEd on the BINDING-STABLE ``source_key`` (episode + span +
        ordinal), which has a DB uniqueness constraint. So two concurrent first writes for the same
        source claim — even bound through different subject_uuids after a merge — converge on ONE
        head and ONE current assertion; there is no read-before-write preflight to race. Both
        ``source_key`` (head identity) and ``assertion_key`` (exact interpreted identity) omit
        subject_uuid, so re-perception after a rebind is idempotent and lands on the same head."""
        params = self._to_params(assertion)
        query = _RECORD_CYPHER
        if isinstance(self._neo4j, FalkorLiteRepository):
            query = _record_cypher(native=True)
            params["assertion_now"] = encode_instant(datetime.now(UTC))
            for name in ("valid_at", "learned_at"):
                if params.get(name) is not None:
                    params[name] = encode_instant(params[name])

        row = execute_copy_fenced(
            self._neo4j,
            normalize_namespace(assertion.namespace),
            read_epoch,
            (assertion.episode_uuid,),
            lambda executor: _written_row(executor.execute(query, params)),
        )
        return {
            "assertion_id": str(row.get("assertion_id") or ""),
            "created": bool(row.get("created")),
            "superseded_prior": bool(row.get("superseded_prior")),
            "binding_pending": bool(row.get("binding_pending")),
            # C.4.4: the node was already bound to a DIFFERENT real entity than this write presented;
            # the write refused to re-bind or add a second owner. The caller must not treat it as bound.
            "binding_mismatch": bool(row.get("binding_mismatch")),
        }

    def backfill_assertion_embeddings(
        self, embed: Callable[[str], "list[float] | None"], *, embed_version: str,
        batch: int = 200, namespace: str | None = None,
    ) -> dict[str, int]:
        """Embed each `:TypedAssertion`'s `stated_span` into a `name_embedding` for observation recall
        (Phase 4a.1). This is the RESUMABLE, VERSIONED backfill of existing history -- "embed at write
        time" (a later slice) covers only NEW assertions.

        RESUMABLE BY CONSTRUCTION: only rows MISSING a current-version embedding are selected, and an
        embedded row drops out of the set, so repeated BOUNDED calls make monotone progress with no
        separate cursor to advance (unlike the scalar consolidation watermark, the "done" predicate IS
        the resume point). VERSIONED: `embed_version` stamps the model that produced the vector; bumping
        it (a model change) re-selects everything for re-embedding -- the caller MUST pass the version
        matching the `embed` callable, or the graph ends up with mixed-dimension vectors. BOUNDED by
        `batch` (a full batch means more may remain). `embed` is INJECTED and returns None on a provider
        error, so a failed embed leaves that row unembedded for a later retry -- never a partial/corrupt
        write. `stated_span` is guaranteed non-null on committed assertions (Phase-0 F6), so this never
        hits an unembeddable row. RECALL-NEUTRAL: it writes a property nothing reads until the
        observation lane (4a.2) indexes it. Returns {embedded, remaining} (remaining after this batch)."""
        ns_pred = " AND a.namespace = $ns" if namespace is not None else ""
        select_params: dict[str, Any] = {"version": str(embed_version)}
        if namespace is not None:
            select_params["ns"] = namespace
        candidates = self._execute(
            f"""
            MATCH (a:TypedAssertion)
            WHERE a.stated_span IS NOT NULL
              AND (a.name_embedding IS NULL OR coalesce(a.embed_version, '') <> $version){ns_pred}
            RETURN a.assertion_id AS id, a.stated_span AS text
            ORDER BY a.assertion_id
            LIMIT $batch
            """,
            params={**select_params, "batch": int(batch)},
        )
        embedded: list[dict[str, Any]] = []
        for c in candidates:
            vec = embed(str(c.get("text") or ""))
            if vec:
                embedded.append({"id": str(c.get("id")), "emb": list(vec)})
        if embedded:
            vector = "vecf32(row.emb)" if isinstance(self._neo4j, FalkorLiteRepository) else "row.emb"
            self._execute(
                f"""
                UNWIND $rows AS row
                MATCH (a:TypedAssertion {{assertion_id: row.id}})
                SET a.name_embedding = {vector}, a.embed_version = $version
                """,
                params={"rows": embedded, "version": str(embed_version)},
            )
        remaining_rows = self._execute(
            f"""
            MATCH (a:TypedAssertion)
            WHERE a.stated_span IS NOT NULL
              AND (a.name_embedding IS NULL OR coalesce(a.embed_version, '') <> $version){ns_pred}
            RETURN count(a) AS remaining
            """,
            params=select_params,
        )
        remaining = int((remaining_rows[0].get("remaining") if remaining_rows else 0) or 0)
        return {"embedded": len(embedded), "remaining": remaining}

    # ---- read --------------------------------------------------------------------------------

    def assertions_for_entity(
        self, subject_uuid: str, *, include_superseded: bool = False,
        materializable_only: bool = False, namespace: str | None = None,
        read_guarded: bool = False,
    ) -> list[dict[str, Any]]:
        """Assertions bound to an entity, oldest-valid first. By default only the CURRENT version
        per claim (`superseded=false`); `include_superseded=True` returns every version.
        `materializable_only=True` additionally drops `binding_pending` rows — assertions whose
        entity/episode provenance was not bound must NOT feed a UUID-keyed View. `namespace` (C.4.4)
        scopes the read to ONE silo so a fold never mixes two tenants' assertions that happen to share
        a subject_uuid; None = all namespaces (unchanged behavior for existing callers).
        `read_guarded=True` is for text served to a caller: withheld, erased or being-erased rows,
        and rows whose named source cannot be verified, are dropped. The fold keeps every row."""
        preds: list[str] = []
        params: dict[str, Any] = {"u": subject_uuid}
        if not include_superseded:
            preds.append("NOT coalesce(a.superseded, false)")
        if materializable_only:
            preds.append("NOT coalesce(a.binding_pending, false)")
        if namespace is not None:
            preds.append(tenant_scope_cypher("a"))
            params.update(tenant_scope_params(namespace))
        guard = ""
        if read_guarded:
            preds.append(scalar_assertion_visible("a"))
            params.update(same_memory_scope_params())
            guard = f"""{scalar_assertion_erasure_gate("a", "a")}
            {scalar_source_lookup(dialect_for(self._neo4j))}
            WITH a, turn, episode WHERE {SCALAR_SOURCE_VERIFIED_OR_ABSENT}
            WITH a"""
        where = ("WHERE " + " AND ".join(preds)) if preds else ""
        rows = self._execute(
            f"""
            MATCH (a:TypedAssertion {{subject_uuid: $u}})
            {where}{guard}
            OPTIONAL MATCH (te:TurnEvidence {{turn_id: a.episode_uuid}})
            OPTIONAL MATCH (source_ep:Episodic)-[:ADMITTED_ON]->(te)
            WITH a, te, collect(DISTINCT source_ep.uuid) AS admitted_episode_uuids
            // #311: with no admitted episode the turn is the receipt, but only when it is usable
            // View evidence, the write gate refuses any other and would abort the rebuild.
            RETURN a.assertion_id AS assertion_id, a.claim_key AS claim_key,
                   a.subject_uuid AS subject_uuid, a.subject_display AS subject_display,
                   a.namespace AS namespace,
                   a.attribute AS attribute, a.scope AS scope, a.value_kind AS value_kind,
                   a.unit AS unit, a.operation AS operation, a.value AS value,
                   a.value_json AS value_json, a.stated_span AS stated_span,
                   CASE WHEN te IS NULL THEN coalesce(a.episode_uuid, '')
                        ELSE coalesce(admitted_episode_uuids[0], CASE WHEN coalesce(te.evidence_finalized, false) AND NOT coalesce(te.evidence_quarantined, false) THEN te.turn_id END, '') END AS episode_uuid,
                   CASE WHEN te IS NULL THEN coalesce(a.episode_uuid, '')
                        ELSE coalesce(admitted_episode_uuids[0], '') END AS source_episode_uuid,
                   CASE WHEN te IS NULL THEN '' ELSE coalesce(te.turn_id, '') END AS turn_id,
                   a.episode_uuid AS grounding_id, toString(a.valid_at) AS valid_at,
                   toString(a.learned_at) AS learned_at, a.time_basis AS time_basis,
                   a.evidence_tier AS evidence_tier, a.perceiver_version AS perceiver_version,
                   coalesce(a.absolute_semantics, 'ordinary') AS absolute_semantics,
                   coalesce(a.importance, '') AS importance,
                   coalesce(a.count_object, '') AS count_object,
                   coalesce(a.count_item, '') AS count_item,
                   coalesce(a.count_action, '') AS count_action,
                   coalesce(a.count_status, '') AS count_status,
                   coalesce(a.count_target_id, '') AS count_target_id,
                   coalesce(a.count_family, '') AS count_family,
                   coalesce(a.superseded, false) AS superseded,
                   coalesce(a.binding_pending, false) AS binding_pending
            ORDER BY a.valid_at ASC, a.learned_at ASC
            """,
            params=params,
        )
        hydrated = [self._hydrate(dict(r)) for r in rows]
        for row in hydrated:
            row["namespace"] = normalize_namespace(row.get("namespace"))
        return hydrated

    def count_current_assertions(
        self, subject_uuids: list[str], *, namespace: str | None = None
    ) -> int:
        """Count current (non-superseded) assertions for the given subjects."""
        if not subject_uuids:
            return 0
        preds = ["a.subject_uuid IN $subject_uuids", "NOT coalesce(a.superseded, false)"]
        params: dict[str, Any] = {"subject_uuids": list(subject_uuids)}
        if namespace is not None:
            preds.append(tenant_scope_cypher("a"))
            params.update(tenant_scope_params(namespace))
        rows = self._execute(
            f"""
            MATCH (a:TypedAssertion)
            WHERE {' AND '.join(preds)}
            RETURN count(a) AS current_count
            """,
            params=params,
        )
        return int(rows[0]["current_count"] or 0) if rows else 0

    def materializable_assertions_for_entity(
        self, subject_uuid: str, *, namespace: str | None = None, read_guarded: bool = False,
    ) -> list[dict[str, Any]]:
        """Current, fully-bound assertions for an entity — the ONLY rows that may materialize a
        ScalarStateView (excludes binding_pending). `namespace` scopes the fold input to one silo
        (C.4.4); None = all. Explicit alias for the fold input."""
        return self.assertions_for_entity(
            subject_uuid, materializable_only=True, namespace=namespace,
            read_guarded=read_guarded)

    def pending_projection_repairs(
        self,
        *,
        operation_id: str | None = None,
        namespaces: list[str] | None = None,
        limit: int = 200,
        erase_op_id: str | None = None,
        operation_kinds: list[str] | None = None,
        skip_erasing: bool = False,
    ) -> list[dict[str, Any]]:
        """Return durable delete->View repair work in stable FIFO order.

        These receipts are created in the same Neo4j transaction that removes the assertions.  They
        therefore survive the assertions they describe and make a delete/rebuild crash recoverable.
        Scoped calls canonicalize both the allowlist and returned namespaces; unscoped calls return
        them as stored. In both, a TIME_ACTIVATION receipt with no namespace is resolved from its
        assertion, and is skipped when that assertion is missing or ambiguous: it is never taken to
        mean the default silo, as a null or blank delete receipt is.

        ``erase_op_id`` selects the receipts of one erase: its deletes write ``<op_id>:<suffix>``
        operation ids, one suffix per delete.

        ``skip_erasing`` leaves out receipts whose own namespace lists an erase, before the LIMIT,
        so they cannot crowd out the others.  It is a check at read time, not a lock.
        """
        preds = ["rr.status = 'pending'"]
        params: dict[str, Any] = {"limit": int(limit)}
        if operation_id is not None:
            preds.append("rr.operation_id = $operation_id")
            params["operation_id"] = operation_id
        if erase_op_id is not None:
            if not erase_op_id:
                raise ValueError("erase_op_id must be non-blank")
            preds.append("rr.operation_id STARTS WITH $erase_op_prefix")
            params["erase_op_prefix"] = f"{erase_op_id}:"
        if operation_kinds is not None:
            preds.append("rr.operation_kind IN $operation_kinds")
            params["operation_kinds"] = list(operation_kinds)
        idle_query = ""
        if skip_erasing:
            idle_query = f"""
            {fence_idle_match_cypher("rr", fence_var="pre")}
            WITH rr, pre WHERE {fence_idle_cypher("pre")}
            """
        namespace_projection = "namespace_key"
        resolve_claim = """
            OPTIONAL MATCH (source:TypedAssertion {assertion_id: rr.operation_id})
            WHERE rr.operation_kind = 'TIME_ACTIVATION' AND rr.namespace IS NULL
            WITH rr, collect(source) AS claims
            WITH rr, CASE WHEN size(claims) = 1 THEN head(claims) END AS claim"""
        if namespaces is None:
            scope_query = f"""{resolve_claim}
            WITH rr,
                 CASE
                     WHEN rr.namespace IS NOT NULL THEN rr.namespace
                     WHEN claim IS NOT NULL THEN {silo_key_cypher("claim")}
                 END AS namespace_key
            WHERE coalesce(rr.operation_kind, '') <> 'TIME_ACTIVATION'
               OR namespace_key IS NOT NULL
            """
        else:
            params["namespaces"] = _canonical_namespace_allowlist(namespaces)
            scope_query = f"""{resolve_claim}
            WITH rr,
                 CASE
                     WHEN rr.namespace IS NOT NULL THEN {silo_key_cypher("rr")}
                     WHEN claim IS NOT NULL THEN {silo_key_cypher("claim")}
                 END AS namespace_key
            WHERE namespace_key IN $namespaces
            """
        rows = self._execute(
            f"""
            MATCH (rr:ScalarProjectionRepair)
            WHERE {' AND '.join(preds)}
            {idle_query}{scope_query}
            RETURN rr.repair_key AS repair_key, rr.operation_id AS operation_id,
                   rr.operation_kind AS operation_kind, rr.subject_uuid AS subject_uuid,
                   {namespace_projection} AS namespace, toString(rr.started_at) AS started_at
            ORDER BY rr.started_at ASC, rr.repair_key ASC
            LIMIT $limit
            """,
            params=params,
        )
        return [dict(row) for row in rows]

    def claim_due_scalar_activations(
        self,
        *,
        as_of: str,
        namespaces: list[str] | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Atomically turn due future assertions into durable projection-repair work (G19).

        The fallback ``valid_at > recorded_at`` discovers future rows written before the explicit
        activation_pending property existed. Claiming clears the bit and creates the receipt in one
        transaction, so a crash can only leave replayable work, never a lost wake-up. Allowlists and
        new receipt namespaces use the canonical silo key, so blank/default rows match an explicit
        default scope.
        """
        assertion_silo_key = silo_key_cypher("a")
        ns_pred = f" AND {assertion_silo_key} IN $namespaces" if namespaces is not None else ""
        due_ns_pred = f" AND {silo_key_cypher('due')} IN $namespaces" if namespaces is not None else ""
        activation_key = (
            repair_key_expression("a.assertion_id", "'TIME_ACTIVATION'", assertion_silo_key, "a.subject_uuid")
            if isinstance(self._neo4j, FalkorLiteRepository)
            else "'TIME_ACTIVATION\u001f' + a.assertion_id"
        )
        # Fence-closed rule (P): no repair row is created in a namespace whose fence lists an erase.
        # 1. ``due`` picks candidates; the ``pre`` check only keeps closed namespaces from using up
        #    the LIMIT, it proves nothing. 2. Every chosen namespace's fence is locked (sorted key
        #    order) before the next step reads anything. 3. Only keys whose locked fence is idle
        #    stay open. 4. The assertions are matched AGAIN, after the locks, with every due
        #    condition re-checked and restricted to the open keys; only then SET and MERGE.
        # ``$as_of`` is the lock nonce: it only forces the write lock and nothing reads it.
        lock_keys = fence_key_cypher("due")
        rows = self._execute(
            f"""
            MATCH (due:TypedAssertion)
            WHERE NOT coalesce(due.superseded, false)
              AND NOT coalesce(due.binding_pending, false)
              AND due.valid_at <= {self._instant_expression('as_of')}
              AND coalesce(due.activation_pending, due.valid_at > due.recorded_at){due_ns_pred}
            {fence_idle_match_cypher("due", fence_var="pre")}
            WITH due, pre WHERE {fence_idle_cypher("pre")}
            WITH due ORDER BY due.valid_at ASC, due.assertion_id ASC LIMIT $limit
            WITH collect(due.assertion_id) AS chosen_ids, collect(DISTINCT {lock_keys}) AS chosen_keys
            UNWIND chosen_keys AS lock_key
            WITH chosen_ids, lock_key ORDER BY lock_key
            {fence_lock_cypher("lock_key", nonce_param="as_of", now_expression=self._instant_expression(None))}
            WITH chosen_ids, collect(f) AS locked_fences
            WITH chosen_ids,
                 [g IN locked_fences WHERE {fence_idle_cypher("g")} | g.namespace_key] AS open_keys
            UNWIND chosen_ids AS chosen_id
            MATCH (a:TypedAssertion {{assertion_id: chosen_id}})
            WHERE NOT coalesce(a.superseded, false)
              AND NOT coalesce(a.binding_pending, false)
              AND a.valid_at <= {self._instant_expression('as_of')}
              AND coalesce(a.activation_pending, a.valid_at > a.recorded_at){ns_pred}
              AND {fence_key_cypher("a")} IN open_keys
            WITH a ORDER BY a.valid_at ASC, a.assertion_id ASC
            SET a.activation_pending = false, a.activation_claimed_at = {self._instant_expression(None)}
            MERGE (rr:ScalarProjectionRepair {{
                repair_key: {activation_key}
            }})
            ON CREATE SET rr.operation_id = a.assertion_id,
                          rr.operation_kind = 'TIME_ACTIVATION',
                          rr.namespace = {assertion_silo_key}, rr.subject_uuid = a.subject_uuid,
                          rr.status = 'pending', rr.started_at = {self._instant_expression(None)},
                          rr.due_at = a.valid_at
            RETURN rr.repair_key AS repair_key, rr.operation_id AS operation_id,
                   rr.operation_kind AS operation_kind, rr.subject_uuid AS subject_uuid,
                   rr.namespace AS namespace, toString(rr.started_at) AS started_at
            """,
            params={
                "as_of": as_of,
                "namespaces": _canonical_namespace_allowlist(namespaces),
                "limit": int(limit),
            },
        )
        return [dict(r) for r in rows]

    def fetch_assertion_contributors(
        self, *, assertion_ids: list[str], relations: dict[str, str] | None = None,
        limit: int = 8, namespace: str | None = None,
    ) -> dict[str, Any]:
        """Hydrate already-selected expiry/as-of contributors (7.J), without a new time lens.

        Check a bounded prefix before applying the page limit. The total only covers verified rows
        and is unknown if the prefix cannot exhaust the input. Synthetic verdicts have no cursor.
        """
        bounded, fully_scanned = _synthetic_contributor_sample(assertion_ids)
        if not bounded:
            return {"contributors": [], "total": 0, "truncated": False, "next_offset": None}
        rows = self._execute(
            f"""
            UNWIND range(0, size($ids) - 1) AS ordinal
            MATCH (a:TypedAssertion {{assertion_id: $ids[ordinal]}})
            WHERE {tenant_scope_cypher("a", scheme=TenancyScheme.NAMESPACE_PROPERTY)}
            WITH ordinal, collect(DISTINCT a) AS matches
            WHERE size(matches) = 1
            WITH ordinal, matches[0] AS a
            WHERE {scalar_assertion_visible("a")}
            {scalar_assertion_erasure_gate("a", "a, ordinal")}
            {scalar_source_lookup(dialect_for(self._neo4j))}
            WITH a, ordinal, turn, episode
            WHERE {SCALAR_SOURCE_VERIFIED_OR_ABSENT}
            WITH a, ordinal, turn, episode ORDER BY ordinal
            WITH count(*) AS verified_total,
                 collect({{a: a, ordinal: ordinal, turn: turn, episode: episode}})[0..$limit] AS page
            UNWIND page AS item
            WITH verified_total, item.a AS a, item.ordinal AS ordinal,
                 item.turn AS turn, item.episode AS episode
            RETURN verified_total, a.assertion_id AS assertion_id, a.operation AS operation,
                   coalesce(a.value, a.value_json) AS value, a.stated_span AS stated_span,
                   toString(a.valid_at) AS valid_at, a.evidence_tier AS evidence_tier,
                   coalesce(turn.turn_id, episode.uuid, '') AS episode_uuid, a.time_basis AS time_basis,
                   turn.text AS turn_text, ordinal
            ORDER BY ordinal
            """,
            params={"ids": bounded, "limit": max(1, min(int(limit), _SYNTHETIC_CONTRIBUTOR_SCAN_CAP)),
                    **tenant_scope_params(namespace), **same_memory_scope_params()},
        )
        verified_total = int(rows[0]["verified_total"]) if rows else 0
        hydrated = [dict(row) for row in rows]
        for row in hydrated:
            row.pop("ordinal", None)
            row.pop("verified_total")
            row["relation"] = (relations or {}).get(str(row["assertion_id"]), "CONTRIBUTOR")
        return {
            "contributors": hydrated,
            "total": verified_total if fully_scanned else None,
            "truncated": not fully_scanned or len(hydrated) < verified_total,
            "next_offset": None,
        }

    def mark_projection_repair_complete(self, repair_key: str) -> bool:
        """Complete one deletion repair only after its subject was successfully rebuilt."""
        rows = self._execute(
            f"""
            MATCH (rr:ScalarProjectionRepair {{repair_key: $repair_key}})
            WHERE rr.status = 'pending'
            SET rr.status = 'complete', rr.completed_at = {self._instant_expression(None)}
            RETURN count(rr) AS completed
            """,
            params={"repair_key": repair_key},
        )
        return bool(rows and int(rows[0].get("completed", 0) or 0))

    def suppressible_provenance(
        self, *, namespace: str, candidate_uuids: list[str]
    ) -> list[dict[str, Any]]:
        """Deterministic provenance for Step-7 View suppression (read-only, no fuzzy matching).

        ``candidate_uuids`` are RECALL CANDIDATE uuids -- `:Entity` semantic-memory nodes recall
        surfaced -- NOT episode uuids. Those two uuid spaces are DISJOINT, so the candidate is joined
        to the typed-assertion log through the SHARED SOURCE EPISODE, menhir's universal provenance
        edge `(:Episodic)-[:MENTIONS]->(:Entity)`: the value memory `n` and the stale typed assertion
        `c` both derive from the same ingest. `c.episode_uuid` names that source in one of two ways:

        * a `:TurnEvidence.turn_id` (production). The episode that MENTIONS `n` is the turn's
          projection, or the Graphiti episode the projection resolved to; only the projection
          carries `evidence_projection_of`. An erased or withheld receipt or turn closes this route.
        * the uuid of the MENTIONS episode itself (legacy and direct ingest).

        `ADMITTED_ON` is not followed: it also links an agent's own memory to the turn it cites.
        A reading of a turn that was since withdrawn or re-read is no longer what the user said, so a
        superseded assertion counts only when it names the episode.

        ``view_value`` and ``view_valid_at`` are the latest stated value. ``current_value``,
        ``current_display`` and ``current_valid_at`` are the View's own, which also count later changes:
        after "I own 37" and "I sold 17" they say 20, not 37. Say what is true now with those.

        Provenance link is SLOT IDENTITY among grounded typed assertions, joined to the candidate via
        that shared episode -- NOT a `SUPERSEDES` edge, and NOT text/slot matching on the entity.
        Cross-episode value replacement in menhir does NOT mark the older assertion superseded or draw
        a SUPERSEDES edge (that edge only forms on same-source-claim re-perception); the older value
        survives as a distinct `superseded=false` absolute assertion for the same slot that the fold
        did not select. So a candidate `n` is suppressible iff its source episode is the SOURCE
        (`episode_uuid`, as above) of a grounded absolute assertion `c` whose exact slot 5-tuple
        (subject+attribute+scope+value_kind+unit) carries a current `scalar_state` View, where the
        authority value/valid_at/evidence come from the LATEST assertion `latest` of that slot (the
        newest structurally eligible setter). Source/erasure proof is a veto on the selected anchor:
        failure never grants authority to an older setter. Conflicting equal-time values abstain
        here rather than guessing or reimplementing the fold's correction policy.
        The gate re-checks everything (different value + strictly older +
        grounded tier + sole current View), so a candidate whose source episode backs the LATEST
        assertion is dropped as same-value. The returned ``candidate_uuid`` is the ENTITY uuid
        `n.uuid`, so the planner's suppression set stays in recall's candidate space. Empty candidate
        set -> no query."""
        if not candidate_uuids:
            return []
        dialect = dialect_for(self._neo4j)
        rows = self._execute(
            f"""
            MATCH (epi:Episodic)-[:MENTIONS]->(n:Entity)
            WHERE n.uuid IN $uuids
              AND {verified_memory_scope_cypher("n")} AND {verified_memory_scope_cypher("epi")}
              AND {scalar_row_visible("n")} AND {scalar_episode_visible("epi")}
            {scalar_erasure_gate("epi", "epi, n")}
            {scalar_erasure_gate("n", "epi, n")}
            {_suppression_source_ids(dialect)}
            MATCH (c:TypedAssertion)
            WHERE {tenant_scope_cypher("c", scheme=TenancyScheme.NAMESPACE_PROPERTY)}
              AND {scalar_assertion_visible("c")}
              AND c.operation IN {SETS_VALUE_OPS_CYPHER} AND c.episode_uuid = source_id
              AND NOT (by_turn AND coalesce(c.superseded, false))
            {scalar_assertion_erasure_gate("c", "n, c")}
            {scalar_effective_by_cutoff(dialect, assertion="c", bindings="n, c")}
            {replaced_value_match_cypher(dialect, carry="n")}
            RETURN n.uuid AS candidate_uuid, {REPLACED_VALUE_FIELDS}
            """,
            params={
                **tenant_scope_params(normalize_namespace(namespace)), "uuids": list(candidate_uuids),
                "scalar_read_cutoff": datetime.now(UTC).isoformat(), **same_memory_scope_params(),
            },
        )
        return [dict(r) for r in rows]
