"""Neo4j graph operations for verifiers — the source-of-truth binding layer.

A verifier is a plain `(:Entity {is_verifier:true})` node holding a binding (kind + params + the
register coordinates it maintains). It is data, not code: the executor that reads the live source
lives in `menhir.services.verifier_sync.DEFAULT_EXECUTORS`.

Edges:
  (register:Entity {view_kind:'counter'})-[:VERIFIED_BY]->(verifier)   -- the value it maintains
  (belief:Entity)-[:REFERENCES]->(register)                            -- prose that relies on it

Beliefs are flagged (`needs_review`, `review_reason`) when their register's value changes, so recall
can down-rank prose that now restates a stale value instead of asserting it as current truth.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any
from uuid import uuid4

from menhir.domain.namespace import (
    namespace_to_group_id,
    normalize_namespace,
    stamped_namespace,
)
from menhir.infrastructure.cypher import non_derived_view_cypher


def _namespace_of(alias: str) -> str:
    """Compare persisted default-silo spellings without rewriting legacy nodes.

    Aliases are fixed identifiers at the call sites below, never graph/user input.
    """
    return (
        f"CASE WHEN coalesce({alias}.namespace, '') IN ['', 'default'] "
        f"THEN 'default' ELSE {alias}.namespace END"
    )


def verifier_namespace_cypher(alias: str) -> str:
    """Public spelling of :func:`_namespace_of` for the FalkorDBLite repository."""
    return _namespace_of(alias)


def verifier_key_for(kind: str, params: dict[str, Any], subject: str, counter: str) -> str:
    """Canonical verifier binding key, identical on Neo4j and FalkorDBLite (#1252)."""
    canon = json.dumps(params, sort_keys=True, separators=(",", ":"))
    return f"{kind}::{subject.strip().lower()}::{counter.strip().lower()}::{canon}"


def legacy_verifier_key_for(
    namespace: str, kind: str, params: dict[str, Any], subject: str, counter: str
) -> str:
    """Pre-#1252 FalkorDBLite binding key (SHA-256 of ns|kind|subject|counter|params).

    Only used to *find* legacy ``:Verifier`` nodes during adoption; new nodes always
    carry :func:`verifier_key_for`. The stamped namespace is normalized the way the
    canonical writer stamps it, which covers the spellings the legacy writer emitted
    for the default silo (``''`` and ``'default'`` both normalize to ``'default'``).
    """
    params_json = json.dumps(params, sort_keys=True, separators=(",", ":"))
    ns = stamped_namespace(normalize_namespace(namespace))
    key_raw = f"{ns}|{kind}|{subject}|{counter}|{params_json}"
    return hashlib.sha256(key_raw.encode("utf-8")).hexdigest()


def legacy_verifier_match_cypher() -> str:
    """Predicate matching a legacy verifier node for the binding in the params.

    Matches either key spelling (canonical or legacy Falkor SHA) or the binding
    coordinates under either property naming (``verifier_kind``/``kind``), in the
    same normalized silo. A node already canonical for a *different* binding (same
    coordinates, different params, hence a different key) is never a match.
    Params: ``$key``, ``$legacy_key``, ``$kind``, ``$subject``, ``$counter``,
    ``$ns`` (normalized namespace).
    """
    return (
        "(v.verifier_key IN [$key, $legacy_key] "
        "OR (coalesce(v.verifier_kind, v.kind) = $kind "
        "AND v.register_subject = $subject AND v.register_counter = $counter)) "
        f"AND ({verifier_namespace_cypher('v')}) = $ns "
        "AND NOT (coalesce(v.is_verifier, false) = true AND v.verifier_key IS NOT NULL "
        "AND NOT v.verifier_key IN [$key, $legacy_key])"
    )


def candidate_verifier_evidence_cypher() -> str:
    """Same-silo register observations for a ranked Entity, in its metadata query.

    Read the binding's last successful observation even through an older referenced register
    version. This is evidence about the register, never a re-verification of the prose.

    ``REFERENCES_REGISTER`` was the pre-#1252 FalkorDBLite edge spelling; accepting it here
    keeps beliefs linked by the legacy Falkor writer readable until they are re-linked.
    """
    return f"""
    [
        (n)-[:REFERENCES|REFERENCES_REGISTER]->(reg:Entity)-[:VERIFIED_BY]->(v:Entity)
        WHERE {non_derived_view_cypher('n')} AND reg.view_kind = 'counter'
          AND v.is_verifier = true
          AND ({_namespace_of('n')}) = ({_namespace_of('reg')})
          AND ({_namespace_of('n')}) = ({_namespace_of('v')})
        | {{verifier_uuid: v.uuid, register_subject: v.register_subject,
            register_counter: v.register_counter, value: v['last_value'],
            display: v['last_display'], last_verified_at: toString(v['last_verified_at']),
            last_probe_at: toString(v['last_probe_at']), last_probe_status: v['last_probe_status']}}
    ] AS verifier_evidence"""


class VerifierRepository:
    """Neo4j operations for graph-native verifiers and their dependents."""

    def __init__(self, neo4j: Any) -> None:
        self._neo4j = neo4j

    @staticmethod
    def _verifier_key(kind: str, params: dict[str, Any], subject: str, counter: str) -> str:
        return verifier_key_for(kind, params, subject, counter)

    # ------------------------------------------------------------------ seeding / linking

    def upsert_verifier(
        self,
        *,
        kind: str,
        params: dict[str, Any],
        register_subject: str,
        register_counter: str,
        namespace: str = "agent-status",
    ) -> str:
        """Create (or return) the verifier node for a (kind, register) binding. Idempotent on a
        deterministic key so re-seeding never duplicates. Returns the verifier uuid.

        Legacy adoption (#1252): a node written before the canonical shape existed -- unstamped
        or ``''``-namespace Neo4j node, or a replayed legacy Falkor ``:Verifier`` node -- is
        upgraded in place to the canonical (``:Entity``, ``is_verifier``, ``verifier_key``,
        ``verifier_kind``/``verifier_params``) shape instead of duplicated by the MERGE below.
        The upgrade preserves the node's uuid and every ``last_*`` observation.
        """
        key = self._verifier_key(kind, params, register_subject, register_counter)
        write_params = {
            "key": key,
            "legacy_key": legacy_verifier_key_for(
                namespace, kind, params, register_subject, register_counter
            ),
            "uuid": str(uuid4()),
            "kind": kind,
            "params": json.dumps(params, sort_keys=True),
            "subject": register_subject,
            "counter": register_counter,
            "ns": normalize_namespace(namespace),
            "ns_stamped": stamped_namespace(normalize_namespace(namespace)),
            "group_id": namespace_to_group_id(normalize_namespace(namespace)),
            "name": f"verifier: {register_subject}.{register_counter} <- {kind}",
        }
        adopted = self._neo4j.execute(
            f"""
            MATCH (v)
            WHERE {legacy_verifier_match_cypher()}
              AND NOT (coalesce(v.is_verifier, false) = true
                       AND v.verifier_key = $key AND v.namespace = $ns_stamped)
            SET v:Entity,
                v.is_verifier = true,
                v.verifier_key = $key,
                v.verifier_kind = $kind,
                v.verifier_params = $params,
                v.register_subject = $subject,
                v.register_counter = $counter,
                v.group_id = $group_id,
                v.namespace = $ns_stamped,
                v.name = coalesce(v.name, $name),
                v.uuid = coalesce(v.uuid, $uuid),
                v.created_at = coalesce(v.created_at, datetime())
            REMOVE v.kind, v.params_json, v:Verifier
            RETURN v.uuid AS uuid
            """,
            params=write_params,
        )
        if adopted:
            return str(adopted[0]["uuid"])
        rows = self._neo4j.execute(
            """
            MERGE (v:Entity {is_verifier: true, verifier_key: $key, namespace: $ns_stamped})
            ON CREATE SET v.uuid = $uuid,
                          v.verifier_kind = $kind,
                          v.verifier_params = $params,
                          v.register_subject = $subject,
                          v.register_counter = $counter,
                          v.group_id = $group_id,
                          v.namespace = $ns_stamped,
                          v.name = $name,
                          v.created_at = datetime()
            RETURN v.uuid AS uuid
            """,
            params=write_params,
        )
        return str(rows[0]["uuid"]) if rows else ""

    def link_reference(self, *, belief_uuid: str, register_uuid: str) -> bool:
        """Record that a (free-text) belief relies on a register's value: belief -[:REFERENCES]-> reg."""
        rows = self._neo4j.execute(
            f"""
            MATCH (b:Entity {{uuid: $belief}}), (r:Entity {{uuid: $register}})
            WHERE ({_namespace_of('b')}) = ({_namespace_of('r')})
            MERGE (b)-[rel:REFERENCES]->(r)
            ON CREATE SET rel.created_at = datetime()
            RETURN r.uuid AS uuid
            """,
            params={"belief": belief_uuid, "register": register_uuid},
        )
        return bool(rows)

    # ------------------------------------------------------------------ sync-time reads/writes

    def list_verifiers(self) -> list[dict[str, Any]]:
        rows = self._neo4j.execute(
            """
            MATCH (v:Entity {is_verifier: true})
            RETURN v.uuid AS uuid, v.verifier_kind AS verifier_kind,
                   v.verifier_params AS verifier_params,
                   v.register_subject AS register_subject,
                   v.register_counter AS register_counter, v.namespace AS namespace
            """,
            params={},
        )
        return [dict(r) for r in rows]

    def ensure_verified_edge(self, *, register_uuid: str, verifier_uuid: str) -> bool:
        """register -[:VERIFIED_BY]-> verifier. MERGE keeps it idempotent as the register supersedes
        (a fresh current-version register uuid links itself on the next sync)."""
        rows = self._neo4j.execute(
            f"""
            MATCH (r:Entity {{uuid: $register}}), (v:Entity {{uuid: $verifier}})
            WHERE ({_namespace_of('r')}) = ({_namespace_of('v')})
            MERGE (r)-[rel:VERIFIED_BY]->(v)
            ON CREATE SET rel.created_at = datetime()
            RETURN r.uuid AS uuid
            """,
            params={"register": register_uuid, "verifier": verifier_uuid},
        )
        return bool(rows)

    def stamp_verifier(self, *, verifier_uuid: str, value: float, display: str, at: str) -> None:
        """Record the last successful re-derivation on the verifier node (freshness provenance)."""
        self._neo4j.execute(
            """
            MATCH (v:Entity {uuid: $uuid})
            SET v.last_verified_at = datetime($at),
                v.last_value = $value,
                v.last_display = $display,
                v.last_probe_at = datetime($at),
                v.last_probe_status = 'refreshed'
            """,
            params={"uuid": verifier_uuid, "at": at, "value": float(value), "display": display},
        )

    def stamp_probe(self, *, verifier_uuid: str, status: str, at: str) -> None:
        """Record an attempt independently of last successful verification; no values/errors."""
        if status not in {"pending", "error", "source_unavailable", "skipped_unknown_kind"}:
            raise ValueError("Probe status cannot assert successful verification")
        self._neo4j.execute(
            """
            MATCH (v:Entity {uuid: $uuid})
            SET v.last_probe_at = datetime($at), v.last_probe_status = $status
            """,
            params={"uuid": verifier_uuid, "at": at, "status": status},
        )

    def flag_referencing_beliefs(
        self, *, verifier_uuid: str, new_value: float, display: str, at: str
    ) -> int:
        """When a verifier's value changes, flag every belief that REFERENCES its register(s) for
        review, so recall can down-rank prose that may now restate a stale value. Returns the count.
        Registers themselves are excluded (they self-supersede via record_counter)."""
        rows = self._neo4j.execute(
            f"""
            MATCH (v:Entity {{uuid: $verifier}})<-[:VERIFIED_BY]-(reg:Entity)<-[:REFERENCES]-(b:Entity)
            WHERE {non_derived_view_cypher("b")}
              AND ({_namespace_of('b')}) = ({_namespace_of('v')})
              AND ({_namespace_of('reg')}) = ({_namespace_of('v')})
            SET b.needs_review = true,
                b.review_reason = 'verifier value changed to ' + $display,
                b.review_flagged_at = datetime($at)
            RETURN count(DISTINCT b) AS flagged
            """,
            params={"verifier": verifier_uuid, "display": display, "at": at},
        )
        return int(rows[0]["flagged"]) if rows else 0
