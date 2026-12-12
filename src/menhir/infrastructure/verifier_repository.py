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
from collections.abc import Iterable, Mapping
from typing import Any
from uuid import uuid4

from menhir.infrastructure.graph_telemetry import graph_operations
from menhir.domain.namespace import (
    DEFAULT_NAMESPACE,
    namespace_to_group_id,
    normalize_namespace,
    stamped_namespace,
)
from menhir.infrastructure.cypher import non_derived_view_cypher
from menhir.infrastructure.cypher_dialect import dialect_for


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
    """Reproduce the historical SHA exactly, including an explicit empty prefix."""
    params_json = json.dumps(params, sort_keys=True, separators=(",", ":"))
    ns = stamped_namespace(namespace)
    key_raw = f"{ns}|{kind}|{subject}|{counter}|{params_json}"
    return hashlib.sha256(key_raw.encode("utf-8")).hexdigest()


def legacy_verifier_keys_for(
    namespace: str, kind: str, params: dict[str, Any], subject: str, counter: str
) -> list[str]:
    """Both default-silo spellings were persisted before namespace normalization."""
    ns = normalize_namespace(namespace)
    prefixes = (ns, "") if ns == DEFAULT_NAMESPACE else (ns,)
    return [legacy_verifier_key_for(prefix, kind, params, subject, counter) for prefix in prefixes]


def verifier_candidate_cypher() -> str:
    """Phase-1 read: every node that could be this binding or a legacy form of it (#1252).

    Broad on purpose -- either key spelling, or the binding coordinates under either
    property naming -- restricted to the normalized silo. Classification (which
    candidates may be adopted, which are disqualified by a conflicting stored key,
    and when ambiguity must fail) happens in :func:`select_verifier_candidate`,
    where the full stored binding can be compared. Params: ``$key``,
    ``$legacy_keys``, ``$kind``, ``$subject``, ``$counter``, ``$ns`` (normalized).
    """
    return f"""
    MATCH (v)
    WHERE ({verifier_namespace_cypher('v')}) = $ns
      AND (v.verifier_key = $key OR v.verifier_key IN $legacy_keys
           OR (coalesce(v.verifier_kind, v.kind) = $kind
               AND v.register_subject = $subject
               AND v.register_counter = $counter))
    RETURN labels(v) AS labels, v.uuid AS uuid,
           coalesce(v.is_verifier, false) AS is_verifier,
           v.verifier_key AS verifier_key,
           coalesce(v.verifier_kind, v.kind) AS kind,
           coalesce(v.verifier_params, v.params_json) AS params_json,
           v.register_subject AS subject, v.register_counter AS counter,
           v.namespace AS namespace
    """


def _canon_params(params: dict[str, Any]) -> str:
    return json.dumps(params, sort_keys=True, separators=(",", ":"))


def _normalized_stored_params(raw: object) -> str | None:
    """Canonical re-dump of a stored params JSON string, or None when absent/unparsable."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    return _canon_params(parsed)


def _verifier_candidate_disposition(
    candidate: dict[str, Any],
    *,
    kind: str,
    want_params: str,
    want_subject: str,
    want_counter: str,
    key: str,
    legacy_keys: list[str],
    ns_normalized: str,
    ns_stamped: str,
) -> str | None:
    """``canonical`` / ``adopt`` / ``None`` (disqualified) for one phase-1 row."""
    if not candidate.get("uuid"):
        return None
    labels = {str(label) for label in (candidate.get("labels") or [])}
    if not labels & {"Entity", "Verifier"}:
        return None
    if normalize_namespace(candidate.get("namespace")) != ns_normalized:
        return None
    stored_key = candidate.get("verifier_key")
    if stored_key is not None and stored_key != key and stored_key not in legacy_keys:
        return None
    if stored_key == key:
        if candidate.get("is_verifier") and candidate.get("namespace") == ns_stamped:
            return "canonical"
        return "adopt"
    if stored_key in legacy_keys:
        return "adopt"
    # Keyless fallback: the complete binding, normalized params included, must match.
    if (
        str(candidate.get("kind") or "") == kind
        and str(candidate.get("subject") or "").strip().lower() == want_subject
        and str(candidate.get("counter") or "").strip().lower() == want_counter
        and _normalized_stored_params(candidate.get("params_json")) == want_params
    ):
        return "adopt"
    return None


def select_verifier_candidate(
    candidates: Iterable[Mapping[str, Any]] | None,
    *,
    kind: str,
    params: dict[str, Any],
    register_subject: str,
    register_counter: str,
    key: str,
    legacy_keys: list[str],
    ns_normalized: str,
    ns_stamped: str,
) -> tuple[str, dict[str, Any] | None]:
    """Classify phase-1 rows for one binding: canonical / adopt / create (#1252).

    Rules, all evaluated before any mutation:
    - a node is a candidate only under a verifier-compatible label
      (``Entity`` or ``Verifier``) in the normalized silo;
    - a stored key that is neither this binding's canonical key nor its legacy
      SHA **disqualifies** the node outright -- including an old ``:Verifier``
      without ``is_verifier`` -- so a different-params binding sharing
      kind/subject/counter is never adopted over;
    - a keyless node qualifies only when the complete binding matches: kind,
      subject and counter under the key's normalization, and the stored params
      equal under canonical re-dump;
    - an existing canonical node (``is_verifier``, canonical key, stamped
      namespace) is preferred and returned untouched, even if adoptable legacy
      duplicates coexist;
    - more than one canonical, or more than one adoptable legacy candidate, is
      ambiguity and raises ``ValueError`` before anything is written.
    """
    canonical: list[dict[str, Any]] = []
    adoptable: list[dict[str, Any]] = []
    want_params = _canon_params(params)
    want_subject = register_subject.strip().lower()
    want_counter = register_counter.strip().lower()
    for row in candidates or []:
        candidate = dict(row)
        disposition = _verifier_candidate_disposition(
            candidate,
            kind=kind,
            want_params=want_params,
            want_subject=want_subject,
            want_counter=want_counter,
            key=key,
            legacy_keys=legacy_keys,
            ns_normalized=ns_normalized,
            ns_stamped=ns_stamped,
        )
        if disposition == "canonical":
            canonical.append(candidate)
        elif disposition == "adopt":
            adoptable.append(candidate)
    binding = f"kind={kind} subject={register_subject} counter={register_counter}"
    if len(canonical) > 1:
        raise ValueError(
            f"ambiguous canonical verifier bindings for {binding}: "
            f"{len(canonical)} nodes; refusing to choose arbitrarily"
        )
    if canonical:
        return "canonical", canonical[0]
    if len(adoptable) > 1:
        raise ValueError(
            f"ambiguous legacy verifier bindings for {binding}: "
            f"{len(adoptable)} adoptable nodes; refusing to adopt arbitrarily"
        )
    if adoptable:
        return "adopt", adoptable[0]
    return "create", None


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


@graph_operations("verifiers")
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
        The upgrade preserves the node's uuid and every ``last_*`` observation. Selection is
        decided in Python from a phase-1 read (:func:`select_verifier_candidate`): a stored
        conflicting key disqualifies, keyless nodes need the complete normalized binding, an
        existing canonical node wins untouched, and ambiguity fails before any mutation.
        """
        key = self._verifier_key(kind, params, register_subject, register_counter)
        legacy_keys = legacy_verifier_keys_for(
            namespace, kind, params, register_subject, register_counter
        )
        ns_normalized = normalize_namespace(namespace)
        ns_stamped = stamped_namespace(ns_normalized)
        write_params = {
            "key": key,
            "uuid": str(uuid4()),
            "kind": kind,
            "params": json.dumps(params, sort_keys=True),
            "subject": register_subject,
            "counter": register_counter,
            "ns": ns_normalized,
            "ns_stamped": ns_stamped,
            "group_id": namespace_to_group_id(ns_normalized),
            "name": f"verifier: {register_subject}.{register_counter} <- {kind}",
        }
        candidates = self._neo4j.execute(
            verifier_candidate_cypher(),
            params={
                "key": key,
                "legacy_keys": legacy_keys,
                "kind": kind,
                "subject": register_subject,
                "counter": register_counter,
                "ns": ns_normalized,
            },
        )
        decision, candidate = select_verifier_candidate(
            candidates,
            kind=kind,
            params=params,
            register_subject=register_subject,
            register_counter=register_counter,
            key=key,
            legacy_keys=legacy_keys,
            ns_normalized=ns_normalized,
            ns_stamped=ns_stamped,
        )
        if decision == "canonical":
            return str((candidate or {})["uuid"])
        if decision == "adopt":
            adopted_uuid = str((candidate or {})["uuid"])
            rows = self._neo4j.execute(
                f"""
                MATCH (v {{uuid: $adopt_uuid}})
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
                    v.created_at = coalesce(v.created_at, {dialect_for(self._neo4j).now()})
                REMOVE v.kind, v.params_json, v:Verifier
                RETURN v.uuid AS uuid
                """,
                params={**write_params, "adopt_uuid": adopted_uuid},
            )
            if not rows:
                raise RuntimeError(
                    f"legacy verifier adoption produced no node: {adopted_uuid}"
                )
            return str(rows[0]["uuid"])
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
