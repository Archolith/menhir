"""A deliberately strict projection extension for the stress harness: per-account ledgers.

Each account is one projection target. Its View holds the balance, the entry count and a
checksum of every entry id folded in, so a lost, duplicated or stale materialization shows up
as an exact mismatch at verification instead of a plausible-looking number.

Versions differ in semantics, so an upgrade really changes results:

- v1: balance = credits - debits (fees ignored)
- v2: balance = credits - debits - fees
- v3: v2 plus ``high_water``, the highest running balance in entry order

A ``poison`` entry makes the fold raise, deterministically. ``CHAOS`` makes the materializer
fail or stall at random; host processes set it from the run's chaos file.
"""

from __future__ import annotations

import hashlib
import json
import random
import time
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
from menhir.domain.projection import (
    ProjectionDefinition,
    ProjectionMaterialization,
    ProjectionTarget,
    evaluate_projection,
)
from menhir.domain.projection_lifecycle import ProjectionWorkToken
from menhir.extensions import EXTENSION_API_VERSION, ProjectionExtension
from menhir.infrastructure.neo4j import Neo4jTransaction
from menhir.infrastructure.view_repository import ViewKind, ViewRepository

DEFINITION_ID = "stress.ledger"
VIEW_KIND_NAME = "stress_ledger_balance"
ENTRY_LABEL = "StressLedgerEntry"
KINDS = ("credit", "debit", "fee")

#: Set by host processes: {"fail_rate": float, "slow_rate": float, "slow_s": float}.
CHAOS: dict[str, float] = {"fail_rate": 0.0, "slow_rate": 0.0, "slow_s": 0.0}


class ChaosFailure(RuntimeError):
    """An injected materializer failure."""


class PoisonEntry(ValueError):
    """A record the fold cannot accept, every time."""


@dataclass(frozen=True)
class Entry:
    entry_id: str
    seq: int
    kind: str
    amount: int


@dataclass(frozen=True)
class _Scoped:
    target: ProjectionTarget
    entry: Entry


def target(namespace: str, account: str) -> ProjectionTarget:
    return ProjectionTarget(subject_id=account, namespace=namespace)


def checksum(entry_ids: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(entry_ids)).encode()).hexdigest()[:16]


def fold_entries(entries: list[Entry], version: int) -> dict[str, Any]:
    """The expected View payload for ``entries`` under ``version``. Used by the fold and the verifier."""
    ordered = sorted(entries, key=lambda e: (e.seq, e.entry_id))
    balance = high_water = 0
    for entry in ordered:
        if entry.kind == "poison":
            raise PoisonEntry(f"poison entry {entry.entry_id}")
        if entry.kind == "credit":
            balance += entry.amount
        elif entry.kind == "debit":
            balance -= entry.amount
        elif entry.kind == "fee" and version >= 2:
            balance -= entry.amount
        high_water = max(high_water, balance)
    payload: dict[str, Any] = {
        "version": version,
        "balance": balance,
        "entries": len(ordered),
        "checksum": checksum([e.entry_id for e in ordered]),
    }
    if version >= 3:
        payload["high_water"] = high_water
    return payload


def _payload_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


class LedgerKind(ViewKind):
    name = VIEW_KIND_NAME
    keyword_indexed = False
    read_fields = "n.view_subject AS account, n.view_payload AS ledger"

    def key_discriminator(self, payload: dict[str, Any]) -> str:
        return self.name

    def signature(self, payload: dict[str, Any]) -> str:
        return hashlib.sha256(_payload_json(payload["ledger"]).encode()).hexdigest()

    def surface(self, subject: str, payload: dict[str, Any]) -> tuple[str, str]:
        return f"{subject} ledger", f"balance {payload['ledger']['balance']}"

    def write_props(self, subject: str, key: str, payload: dict[str, Any]) -> dict[str, Any]:
        return {"view_payload": _payload_json(payload["ledger"]), "view_value": payload["ledger"]["balance"]}

    def parse(self, row: dict[str, Any]) -> dict[str, Any]:
        return {"account": row["account"], "ledger": json.loads(row["ledger"])}


VIEW_KIND = LedgerKind()


def _as_scoped(row: object) -> _Scoped:
    if not isinstance(row, _Scoped):
        raise TypeError("the ledger accepts scoped entries")
    return row


def _definition(version: int) -> ProjectionDefinition:
    def fold(t: ProjectionTarget, rows: tuple[object, ...], _as_of: datetime | None) -> ProjectionMaterialization:
        scoped = [_as_scoped(row) for row in rows]
        payload = fold_entries([row.entry for row in scoped], version)
        return ProjectionMaterialization(t, VIEW_KIND_NAME, payload, tuple(r.entry.entry_id for r in scoped))

    return ProjectionDefinition(
        definition_id=DEFINITION_ID,
        version=version,
        input_assertion_types=frozenset({"ledger_entry"}),
        output_view_kind=VIEW_KIND_NAME,
        assertion_id_resolver=lambda row: _as_scoped(row).entry.entry_id,
        assertion_type_resolver=lambda row: "ledger_entry" if isinstance(row, _Scoped) else "unknown",
        target_resolver=lambda row: _as_scoped(row).target,
        fold=fold,
    )


DEFINITIONS = {version: _definition(version) for version in (1, 2, 3)}


def read_entries(graph: Any, namespace: str, account: str) -> list[Entry]:
    rows = graph.execute(
        f"MATCH (e:{ENTRY_LABEL} {{namespace:$namespace, account:$account}}) "
        "RETURN e.entry_id AS entry_id, e.seq AS seq, e.kind AS kind, e.amount AS amount",
        {"namespace": namespace, "account": account},
    )
    return [Entry(r["entry_id"], int(r["seq"]), r["kind"], int(r["amount"])) for r in rows]


def _materializer(version: int):
    definition = DEFINITIONS[version]

    def materialize(views: ViewRepository, token: ProjectionWorkToken) -> str:
        if CHAOS["slow_rate"] and random.random() < CHAOS["slow_rate"]:
            time.sleep(CHAOS["slow_s"])
        if CHAOS["fail_rate"] and random.random() < CHAOS["fail_rate"]:
            raise ChaosFailure(f"injected failure for {token.work_key[:12]}")
        t = token.target
        if not token.target_present:
            views.neo4j.execute(
                "MATCH (n:Entity {is_view:true, view_kind:$kind, view_subject:$account}) "
                f"WHERE {tenant_scope_cypher('n')} DETACH DELETE n",
                {"kind": VIEW_KIND_NAME, "account": t.subject_id, **tenant_scope_params(t.namespace)},
            )
            return hashlib.sha256(b"retired").hexdigest()
        entries = read_entries(views.neo4j, t.namespace, t.subject_id)
        (outcome,) = evaluate_projection(definition, [_Scoped(t, e) for e in entries])
        if not isinstance(outcome, ProjectionMaterialization):
            raise ValueError("unexpected ledger outcome")
        views.record(VIEW_KIND_NAME, subject=t.subject_id, namespace=t.namespace, ledger=outcome.payload)
        return VIEW_KIND.signature({"ledger": outcome.payload})

    return materialize


def extension(version: int, *, on_retained_work=None) -> ProjectionExtension:
    return ProjectionExtension(
        DEFINITIONS[version], VIEW_KIND, _materializer(version),
        extension_api=EXTENSION_API_VERSION,
        semantic_hash=f"stress-ledger-v{version}",
        on_retained_work=on_retained_work,
    )


def backlog_definition(version: int) -> ProjectionDefinition:
    """A second definition id for the backlog probe, so it never touches the ledger's queue."""
    return replace(DEFINITIONS[version], definition_id="stress.backlog")


def post_entry(tx: Neo4jTransaction, queue: Any, version: int, namespace: str, account: str, entry: Entry) -> None:
    """The producer's write: queue the target first (lock order), then add the record, in one transaction."""
    queue.dirty_target_in_transaction(tx, DEFINITIONS[version], target(namespace, account), reason="ledger_entry")
    tx.execute(
        f"CREATE (:{ENTRY_LABEL} {{namespace:$namespace, account:$account, entry_id:$entry_id, "
        "seq:$seq, kind:$kind, amount:$amount})",
        {"namespace": namespace, "account": account, "entry_id": entry.entry_id,
         "seq": entry.seq, "kind": entry.kind, "amount": entry.amount},
    )
