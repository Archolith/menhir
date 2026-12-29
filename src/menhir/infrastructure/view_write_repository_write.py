"""Version writing: stamp, supersede, and link provenance.

Part of ViewWriteRepositoryMixin; composed by menhir.infrastructure.view_write_repository.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4
from menhir.domain.namespace import normalize_namespace
from menhir.infrastructure.falkor import encode_instant
from menhir.infrastructure.view_models import (
    _SHARED_STAMPS, ViewClass, _is_older, _label_for, _normalize_episode_uuids,
)
from menhir.infrastructure.view_write_repository_core import (
    VIEW_COPY_FENCE_WHERE, logger, _LOST_UPDATE_PREFIX, _Neo4jConstraintError, ViewWriteConflict,
    raise_if_copy_fenced, read_epoch_param,
)
from menhir.infrastructure.view_write_repository_provenance import FACT_REFUSED_GENERIC
from menhir.infrastructure.publish_fence import NewText

class ViewWriteVersionMixin:
    """Version writing: stamp, supersede, and link provenance."""

    def _write_version(
        self, *, kind: str, key: str, subject: str, name: str, summary: str, sig: str,
        extra_props: dict[str, Any], namespace: str | None, valid_at: str, source: str,
        source_confidence: float, episode_uuids: list[str], name_embedding: list[float] | None,
        read_epoch: int | NewText,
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
        authoritative. Without this the reconcile is arrival-ordered and installs stale totals.

        `read_epoch` (ADR 0028) is the namespace epoch read before the text was read, or
        `NEW_TEXT` for text that was not read from memory. A statement that takes the fence lock
        writes nothing while an erase is listed or once the epoch has moved; that refusal raises
        `CopyFenced`."""
        from menhir.domain.namespace import (
            silo_key_cypher,
            stamped_namespace,
            tenant_scope_cypher,
            tenant_scope_params,
        )

        epoch = read_epoch_param(read_epoch)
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
                        {VIEW_COPY_FENCE_WHERE}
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
                            "read_epoch": epoch,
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
                    refresh_props=refresh_props, namespace=namespace, read_epoch=read_epoch,
                )
            elif view_class is ViewClass.FACT and eps:
                prov = self._refresh_fact_provenance(
                    current["uuid"], eps, now, summary_template=summary_template,
                    refresh_props=refresh_props, namespace=namespace, read_epoch=read_epoch,
                )
            elif view_class is ViewClass.FACT:
                namespace_key = normalize_namespace(namespace)
                touched = self._execute_view_mutation(
                    f"""
                    MERGE (f:EvidenceNamespaceFence {{namespace_key: $namespace_key}})
                    ON CREATE SET f.generation = 0, f.created_at = {self._instant_expression('now')}
                    SET f.lock_nonce = $operation_id, f.locked_at = {self._instant_expression('now')}
                    WITH f
                    {VIEW_COPY_FENCE_WHERE}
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
                        "read_epoch": epoch,
                        "now": now,
                        "refresh": dict(refresh_props or {}),
                    },
                )
                if not touched:
                    raise_if_copy_fenced(self.neo4j, namespace_key, epoch)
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
            {VIEW_COPY_FENCE_WHERE}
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
                "extra": extra, "emb": name_embedding, "old": old_uuid, "read_epoch": epoch,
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
                ON CREATE SET gf.generation = 0, gf.created_at = {self._instant_expression('now')}
                SET gf.lock_nonce = $operation_id, gf.locked_at = {self._instant_expression('now')}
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
            {VIEW_COPY_FENCE_WHERE}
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
                  "old": old_uuid, "read_epoch": epoch, **guard_params}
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
                # A write the fence now refuses is not done, whatever the winner holds.
                raise_if_copy_fenced(self.neo4j, namespace_key, epoch)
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
            # The fence first: the other reasons describe a graph the erase may have changed.
            raise_if_copy_fenced(self.neo4j, namespace_key, epoch)
            reason = self._diagnose_refusal(
                label=label, key=key, old_uuid=old_uuid, eps=eps,
                namespace_key=namespace_key, evidence_scope=evidence_scope,
            )
            # With no declared contributors the evidence gates pass trivially, so the
            # compare-and-set is the only way to lose the row, even if the diagnosis read failed.
            # New text has no epoch: an erase released before the diagnosis read leaves no
            # reason behind, and the write is good to repeat.
            unexplained = epoch is None and reason == FACT_REFUSED_GENERIC
            if not eps or unexplained or reason.startswith(_LOST_UPDATE_PREFIX):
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
