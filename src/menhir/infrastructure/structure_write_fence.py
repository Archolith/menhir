"""A cross-process freeze on structure writes, for migrations that must see a still graph.

CF-257 phase 2. A migration that counts rows, reconciles duplicates and then switches a key needs
those steps to run against a graph nothing else is writing. A count taken at T is worthless if a
write lands at T+1.

**Why this is durable state and not a process flag.** Four menhir processes run concurrently on
this deployment -- two `serve` and two `serve-watch` -- and the unattended structure watcher lives
in the latter. A flag in one process's memory is invisible to the other three, so the fence has to
live where all of them already agree: the graph.

**Why admission and counting share one statement.** The obvious shape -- set a flag, then wait for
an active count to hit zero -- has a TOCTOU hole: a writer reads the flag as clear, pauses before
registering itself, and enters after the fence has already counted zero. A flag and a counter
checked separately can never close that. Here a writer is admitted and registered by ONE Cypher
statement, so "frozen" and "no active writers" are a consistent pair rather than two observations
that happen to be adjacent.

**Why entries expire.** A writer killed mid-write cannot release its slot, and a fence that waits
forever on a dead process is an outage rather than a safeguard. Entries carry a start time and the
drain reports -- loudly -- any it treats as abandoned. That is a deliberate trade: a stale entry
means the fence may proceed while a genuinely-wedged writer is still alive, which is why the
threshold is generous and the report is not suppressible.
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from menhir.infrastructure.cypher_dialect import dialect_for

logger = logging.getLogger(__name__)

__all__ = [
    "StructureWritesFrozen",
    "StaleIdentityClaim",
    "FenceHandle",
    "IdentityClaim",
    "StaleStructureScan",
    "StaleObservation",
    "StructureNameOwned",
    "StructureNameConflict",
    "raise_if_structure_renamed",
    "WriteAttribution",
    "WRITE_AUTH_VERIFIED",
    "WRITE_AUTH_SELF_DECLARED",
    "WRITE_AUTH_SYSTEM",
    "record_cypher_for",
    "structure_name_owners",
    "stale_observation_message",
    "last_observation_at",
    "raise_if_stale_observation",
    "issue_structure_scan_generation",
    "lock_structure_project",
    "admit_structure_writer",
    "release_structure_writer",
    "renew_structure_writer",
    "WRITER_RENEW_SECONDS",
    "raise_fence",
    "lower_fence",
    "fence_status",
    "writers_holding_identities",
    "STALE_WRITER_SECONDS",
    "FENCE_ID",

]

#: How long a registered writer may run before the drain treats its slot as abandoned. Generous
#: on purpose: a full structure write on the largest project here is thousands of MERGEs, and
#: reaping a live writer is worse than waiting for a dead one.
STALE_WRITER_SECONDS = 900
#: How often a save of several steps takes a fresh slot.
WRITER_RENEW_SECONDS = 60

FENCE_ID = "singleton"
_FENCE_ID = FENCE_ID

#: Field separator inside a writer entry. Stripped from every component before joining, so a
#: project name containing it cannot shift the fields a transfer parses.
_SEP = "|"


class StructureWritesFrozen(RuntimeError):
    """Raised when a structure write is attempted while the fence is up."""


class StaleIdentityClaim(RuntimeError):
    """The identity a scan settled under is no longer the active binding for its directory."""


class StaleStructureScan(RuntimeError):
    """A newer scan was issued before this captured scan could publish."""


class StaleObservation(StaleStructureScan):
    """A client-supplied observation is not after the last applied observation."""


@dataclass(frozen=True)
class FenceHandle:
    """Proof that a writer was admitted, and the token it must release with."""

    writer_id: str
    project_id: str


@dataclass(frozen=True)
class IdentityClaim:
    """What a settled scan must still be able to prove when it finally writes.

    Not just the id. An id alone is satisfied by an identity that has since been superseded,
    transferred to a different directory, or transferred away and back -- all three of which mean
    the scan in hand describes a directory this identity no longer owns.
    """

    project_id: str
    root_key: str
    generation: int
    host: str

    def as_entry_fields(self) -> tuple[str, ...]:
        return (self.root_key, self.project_id, str(self.generation))


def _writer_id() -> str:
    return f"{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _clean(value: Any) -> str:
    return str(value or "").replace(_SEP, "/")


def admit_structure_writer(
    neo4j: Any, *, label: str = "", claim: IdentityClaim | None = None
) -> FenceHandle:
    """Register a structure writer, or raise if the fence is up or the claim is stale.

    The fence check, the IDENTITY CHECK and both registrations are ONE statement.

    **Why the identity check is here.** It used to be a separate `if scan.project_id` at the choke
    point, which proves only that a field is populated. A scan settles its identity, then scans for
    minutes, then writes from a detached task; in that window a transfer can supersede the identity
    it settled under, and the write then lands in a silo that directory no longer owns -- carrying
    the per-project stale prune with it. Validating the claim in a statement of its own would not
    fix it either: the transfer could land between that statement and this one.

    **Why the first write is a probe.** `SET p.last_admission_probe` looks pointless and is the
    load-bearing line. Neo4j's default isolation is read-committed, and `MERGE` on a node that
    already exists takes no write lock, so reading the identity and then registering would let a
    transfer commit in between -- the claim would be validated against a value that was already
    superseded by the time the writer was admitted. The probe takes the write lock on the identity
    BEFORE the claim is read, so the read that authorises this writer is the read no one else can
    invalidate until it commits. Everything after it is under that lock.

    Ordering is deliberate: this locks the identity and then the fence; `_transfer` locks
    identities only, and release uses the same identity-then-fence order. The paths therefore
    cannot deadlock by taking those locks in reverse order.

    A refused admission leaves only the probe -- an inert timestamp. Both registrations happen in
    one `SET` after every gate, so there is no state in which a writer holds one slot and not the
    other.
    """
    writer_id = _writer_id()
    started = f"{time.time():.0f}"
    if claim is None:
        raise StaleIdentityClaim(
            "A structure writer must present an identity claim. Settle identity first "
            "(services.project_identity_service.settle_project_identity), which returns the "
            "claim this admission validates."
        )

    entry = _SEP.join(
        (writer_id, started, _clean(label), *(_clean(f) for f in claim.as_entry_fields()))
    )
    rows = neo4j.execute(
        """
        MATCH (p:ProjectIdentity {project_id: $project_id})
        SET p.last_admission_probe = timestamp()
        WITH p
        WHERE coalesce(p.state, 'bound') = 'bound'
          AND p.bound_host = $host
          AND p.root_key = $root_key
          AND coalesce(p.claim_generation, 0) = $generation
        MERGE (f:StructureWriteFence {id: $fence_id})
          ON CREATE SET f.frozen = false, f.writers = []
        WITH p, f
        WHERE coalesce(f.frozen, false) = false
        SET p.active_writers = coalesce(p.active_writers, []) + [$entry],
            f.writers = coalesce(f.writers, []) + [$entry]
        RETURN size(f.writers) AS active
        """,
        {
            "fence_id": _FENCE_ID,
            "entry": entry,
            "project_id": claim.project_id,
            "host": claim.host,
            "root_key": claim.root_key,
            "generation": int(claim.generation),
        },
    )
    if rows:
        return FenceHandle(writer_id=writer_id, project_id=claim.project_id)

    # Both refusals return zero rows, so the reason is established afterwards -- on the failure
    # path only, where an extra read costs nothing and a wrong diagnosis costs an hour.
    status = fence_status(neo4j)
    if status.get("frozen"):
        raise StructureWritesFrozen(
            "Structure writes are frozen for a migration"
            + (f": {status.get('reason')}" if status.get("reason") else "")
            + ". This is temporary; retry once the migration reports complete."
        )
    raise StaleIdentityClaim(
        f"Refusing to write structure for {label or '<unknown>'}: the identity this scan settled "
        f"under ({claim.project_id}, generation {claim.generation}) is no longer the active "
        f"binding for {claim.root_key!r} on {claim.host!r}. It was superseded, transferred to "
        f"another directory, or re-issued while this scan was running. Re-scan; the scan in hand "
        f"describes a directory this identity no longer owns, and writing it would carry the "
        f"per-project stale prune into another project's silo."
    )


def issue_structure_scan_generation(neo4j: Any, claim: IdentityClaim) -> int:
    """Mint a monotonic project token before traversal under the migration/identity fence."""
    handle = admit_structure_writer(neo4j, label="begin structure scan", claim=claim)
    try:
        rows = neo4j.execute(
            """
            MATCH (p:ProjectIdentity {project_id: $project_id})
            SET p.last_scan_probe = timestamp()
            WITH p
            WHERE coalesce(p.state, 'bound') = 'bound'
              AND p.bound_host = $host AND p.root_key = $root_key
              AND coalesce(p.claim_generation, 0) = $identity_generation
            SET p.structure_scan_generation =
                coalesce(p.structure_scan_generation, 0) + 1
            RETURN p.structure_scan_generation AS generation
            """,
            {"project_id": claim.project_id, "host": claim.host,
             "root_key": claim.root_key, "identity_generation": claim.generation},
        )
        if not rows:
            raise StaleIdentityClaim("Project identity changed before the structure scan began")
        return int(rows[0]["generation"])
    finally:
        release_structure_writer(neo4j, handle)


_STRUCTURE_PUBLICATION_IDENTITY_MATCH_CYPHER = """
        MATCH (p:ProjectIdentity {project_id: $project_id})
"""

#: The write lock the publication guard takes on the identity before it checks it. The FalkorDB
#: project publication runs it as its first write step instead, after its guards: FalkorDB runs
#: one write command at a time, so nothing changes the identity between the two.
_STRUCTURE_PUBLICATION_PROBE_CYPHER = """
        SET p.last_publication_probe = timestamp()
"""

#: The identity checks. Starts the guard's WHERE, which the observation order continues.
_STRUCTURE_PUBLICATION_IDENTITY_CHECK_CYPHER = """
        WITH p
        WHERE coalesce(p.state, 'bound') = 'bound'
          AND p.bound_host = $host AND p.root_key = $root_key
          AND coalesce(p.claim_generation, 0) = $identity_generation
          AND ($scan_generation IS NULL OR
               p.structure_scan_generation = $scan_generation)
"""

_STRUCTURE_PUBLICATION_GUARD_CYPHER = (
    _STRUCTURE_PUBLICATION_IDENTITY_MATCH_CYPHER
    + _STRUCTURE_PUBLICATION_PROBE_CYPHER.lstrip("\n")
    + _STRUCTURE_PUBLICATION_IDENTITY_CHECK_CYPHER.lstrip("\n")
)

#: Observation ordering ("never backwards"). Appended directly after the publication guard,
#: which ends inside a WHERE, so this continues that WHERE. ``$observation_at`` is the
#: client-supplied scan start (int Unix ns); ``None`` (local ingest) makes it inert.
_STRUCTURE_OBSERVATION_ORDER_CYPHER = """
        AND ($observation_at IS NULL OR p.last_observation_at IS NULL OR $observation_at > p.last_observation_at)
"""

#: Record the applied observation. Placed after the guard/ownership WHERE so it only runs
#: when every gate passed; with ``$observation_at`` null it leaves the property untouched.
#: The WITHs on both sides are required by FalkorDB: it cannot SET directly after the
#: ownership aggregation, nor open a CALL subquery directly after an updating clause.
_STRUCTURE_OBSERVATION_RECORD_CYPHER = """
        WITH p
        SET p.last_observation_at = coalesce($observation_at, p.last_observation_at)
        WITH p
"""

#: The same record plus who/what/how-trusted/when, in the SAME SET so a refused write (which
#: matches no row) leaves the previous attribution untouched. Server time, never client time.
#: The caller must supply ``$write_by``, ``$write_source`` and ``$write_auth``.
_STRUCTURE_PUBLICATION_RECORD_CYPHER = """
        WITH p
        SET p.last_observation_at = coalesce($observation_at, p.last_observation_at),
            p.last_write_by = $write_by,
            p.last_write_source = $write_source,
            p.last_write_auth = $write_auth,
            p.last_write_at = timestamp()
        WITH p
"""

#: ``last_write_auth`` values. Under the shared static key the identity is a self-declared
#: header, so it is reported as such rather than as verified.
WRITE_AUTH_VERIFIED = "verified"
WRITE_AUTH_SELF_DECLARED = "self_declared"
WRITE_AUTH_SYSTEM = "system"


@dataclass(frozen=True)
class WriteAttribution:
    """Who published a structure write, from where, and how far that claim can be trusted."""

    by: str
    source: str
    auth: str

    def params(self) -> dict[str, str]:
        return {
            "write_by": self.by,
            "write_source": self.source,
            "write_auth": self.auth,
        }


def record_cypher_for(attribution: WriteAttribution | None) -> str:
    """The post-gate SET: with attribution when given, the bare observation record otherwise."""
    if attribution is None:
        return _STRUCTURE_OBSERVATION_RECORD_CYPHER
    return _STRUCTURE_PUBLICATION_RECORD_CYPHER

#: Name ownership (one active identity per structure name). Appended to the publication guard
#: wherever the write names a project (`$structure_name`). The project node is MERGEd on
#: `(structure_project_id, structure_path)`, so a second identity writing the same NAME creates a
#: second project node under it and every name-keyed reader (`structure_project: $name`) then sees
#: two projects. Refuse when another id that owns the name still has a `bound` identity; an owner
#: whose identity is superseded/retired/conflicted (or never had one: an inferred placeholder) may
#: be replaced, which keeps `identity_action=new` working. Counting `b` over a null owner id
#: matches nothing, so a name nobody owns yields 0 rivals.
#: Documents use only the rival half: ``ingest_document`` defaults the name to the parent
#: directory, so an identity may write documents under a name it is not indexed as.
_STRUCTURE_NAME_RIVAL_CYPHER = """
        OPTIONAL MATCH (owner:Entity {structure_project: $structure_name, structure_role: 'project'})
        WHERE owner.structure_project_id IS NOT NULL
          AND owner.structure_project_id <> $project_id
        WITH p, collect(owner.structure_project_id) AS owner_ids
        OPTIONAL MATCH (rival:ProjectIdentity)
        WHERE rival.project_id IN owner_ids AND coalesce(rival.state, 'bound') = 'bound'
        WITH p, count(rival) AS rival_owners
        WHERE rival_owners = 0
"""

_STRUCTURE_NAME_RENAME_CYPHER = """\
        OPTIONAL MATCH (own:Entity {structure_project_id: $project_id, structure_path: '.', structure_role: 'project'})
        WHERE own.structure_project <> $structure_name
        WITH p, count(own) AS renamed_owners
        WHERE renamed_owners = 0
"""

_STRUCTURE_NAME_OWNERSHIP_CYPHER = (
    _STRUCTURE_NAME_RIVAL_CYPHER + _STRUCTURE_NAME_RENAME_CYPHER
)


#: Exclusive per-name write lock, taken in its own statement before the publication guard.
_STRUCTURE_NAME_LOCK_CYPHER = (
    "MERGE (l:StructureNameLock {name: $structure_name}) SET l.held_at = timestamp()"
)


class StructureNameOwned(StaleStructureScan):
    """The structure name is owned by another project identity that is still bound."""


class StructureNameConflict(StaleStructureScan):
    """This checkout identity already owns a structure project under a different name."""


def _name_conflict_message(name: str, project_id: str, existing: list[str]) -> str:
    return (
        f"Refusing to write structure under the name {name!r} for {project_id}: this checkout "
        f"is already indexed as {', '.join(repr(e) for e in existing) or '<unknown>'}. "
        "Renaming an indexed checkout is not supported. Nothing was written. Publish under the "
        "existing name, or retire that project first."
    )


def structure_existing_names(tx: _Executor, name: str, project_id: str) -> list[str]:
    """Other structure names the identity *project_id* already owns (rename diagnosis)."""
    rows = tx.execute(
        """
        MATCH (e:Entity {structure_project_id: $project_id, structure_path: '.',
                         structure_role: 'project'})
        WHERE e.structure_project <> $structure_name
        RETURN DISTINCT e.structure_project AS existing_name
        """,
        {"structure_name": name, "project_id": project_id},
    )
    return [str(r.get("existing_name")) for r in rows or []]


def raise_if_structure_renamed(tx: _Executor, name: str, project_id: str) -> None:
    """Raise :class:`StructureNameConflict` when *project_id* is indexed under another name.

    Diagnosis only, after the guarded statement already refused: the gate itself is
    ``renamed_owners`` in :data:`_STRUCTURE_NAME_OWNERSHIP_CYPHER`.
    """
    existing = structure_existing_names(tx, name, project_id)
    if existing:
        raise StructureNameConflict(_name_conflict_message(name, project_id, existing))


def _name_owner_message(name: str, project_id: str, owners: list[str]) -> str:
    return (
        f"Refusing to write structure under the name {name!r} for {project_id}: that name is "
        f"already owned by bound project identity {', '.join(owners) or '<unknown>'}. One active "
        "identity may use a structure name. Nothing was written. Use a different project name, "
        "or retire the other project first (a superseded owner may be replaced)."
    )


class _Executor(Protocol):
    def execute(
        self, query: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]: ...


def structure_name_owners(tx: _Executor, name: str, project_id: str) -> list[str]:
    """Bound project ids other than *project_id* that own the structure *name*."""
    rows = tx.execute(
        """
        MATCH (owner:Entity {structure_project: $structure_name, structure_role: 'project'})
        WHERE owner.structure_project_id IS NOT NULL
          AND owner.structure_project_id <> $project_id
        MATCH (rival:ProjectIdentity {project_id: owner.structure_project_id})
        WHERE coalesce(rival.state, 'bound') = 'bound'
        RETURN DISTINCT rival.project_id AS id
        """,
        {"structure_name": name, "project_id": project_id},
    )
    return [str(r.get("id")) for r in rows or []]


def _iso_utc_from_ns(value: int) -> str:
    seconds, remainder = divmod(int(value), 1_000_000_000)
    moment = datetime.fromtimestamp(seconds, tz=UTC)
    if remainder:
        moment = moment.replace(microsecond=remainder // 1_000)
    return moment.isoformat()


def stale_observation_message(project_id: str, observation_at: int, last: int) -> str:
    """Message naming both observation times (ns and ISO UTC) for a refused older scan."""
    return (
        f"Refusing stale observation for {project_id}: the older scan was refused and "
        f"nothing was written. Its scan_started_at (observation_at) {observation_at} "
        f"({_iso_utc_from_ns(observation_at)}) is not after the last applied "
        f"observation_at {last} ({_iso_utc_from_ns(last)}). "
        "Re-scan at a later observation time before writing."
    )


def last_observation_at(executor: _Executor, project_id: str) -> int | None:
    """The last applied ``last_observation_at`` for *project_id*, or None if never recorded."""
    rows = executor.execute(
        "MATCH (p:ProjectIdentity {project_id:$project_id}) "
        "RETURN p.last_observation_at AS last",
        {"project_id": project_id},
    )
    if not rows:
        return None
    value = rows[0].get("last")
    return None if value is None else int(value)


def raise_if_stale_observation(
    executor: _Executor, project_id: str, observation_at: int | None
) -> None:
    """Raise :class:`StaleObservation` when *observation_at* is not after the stored one.

    Diagnosis only, after the guarded statement already refused: the ordering itself is
    enforced in that statement. ``None`` (local ingest) never raises and never reads.
    """
    if observation_at is None:
        return
    last = last_observation_at(executor, project_id)
    if last is not None and observation_at <= last:
        raise StaleObservation(stale_observation_message(project_id, observation_at, last))


def _locked_names(structure_name: str | None, referred_names: Iterable[str]) -> list[str]:
    """Every structure name to lock, deduplicated, non-empty and sorted."""
    names = {name for name in (structure_name, *referred_names) if name}
    return sorted(names)


def lock_structure_project(
    tx: Any,
    claim: IdentityClaim,
    *,
    scan_generation: int | None = None,
    structure_name: str | None = None,
    referred_names: Iterable[str] = (),
    rename_check: bool = True,
    observation_at: int | None = None,
    attribution: WriteAttribution | None = None,
    record: bool = True,
) -> None:
    """Lock identity and validate a scan inside the transaction that performs every write.

    *attribution*, when given, is recorded on the identity in the same statement as the guard
    (see :data:`_STRUCTURE_PUBLICATION_RECORD_CYPHER`). *record* False checks everything and records
    neither it nor the observation: a save of several steps records both with its last, so that an
    observation cut short can be sent again.

    Document writes pass no generation but still take the same project lock and their name lock,
    so their entity mutation cannot interleave with a structural scan publication.

    *structure_name* additionally enforces name ownership (see
    :data:`_STRUCTURE_NAME_OWNERSHIP_CYPHER`) in the same statement as the identity guard.
    *rename_check* (default True) selects the ownership clause: False appends only the
    rival-owner half (:data:`_STRUCTURE_NAME_RIVAL_CYPHER`) for document writes, where an
    identity may write under a name it is not indexed as.

    *referred_names* are extra structure names to lock: a publish also writes the project row of
    every project it refers to, so those names take the same name lock (never an ownership
    check).

    *observation_at* (client-supplied scan start, int Unix ns) additionally enforces
    never-backwards ordering in the same statement: it must be after the stored
    ``last_observation_at``, which is then recorded in that statement. ``None`` (local
    ingest) leaves the condition true and the property untouched.

    **Name lock.** The guard locks only the writer's own :ProjectIdentity, and the project entity
    is MERGEd on (structure_project_id, structure_path), so two DIFFERENT identities publishing
    the same unclaimed name would each read "no owner" and both commit. When *structure_name* or
    *referred_names* are given, a separate EARLIER statement per name therefore takes an exclusive
    write lock on ``(:StructureNameLock {name})`` (held until commit; uniqueness constraint
    ``structure_name_lock_unique`` guarantees one node per name). Being a separate statement, the
    guard's ownership read runs after the lock is held and sees the winner's committed project.

    **FalkorDB takes no name lock.** ``FalkorLiteRepository.publish_project`` reads name ownership
    and writes the project in ONE command, and the store runs write commands one at a time, so a
    rival cannot observe "no owner" and commit in between. The race is covered by
    ``tests/infrastructure/test_falkor_native_publication.py``, see
    ``test_two_identities_racing_for_one_name_have_one_winner``.

    **Global lock order: name locks in sorted name order, then own identity.** Every caller that
    passes a name (publish, refresh_indexed_binding and document writes, which now take their
    name lock too) goes through here, so it is the only order. Admission and release take
    identity-then-fence but in their own already-committed transactions, so no cycle exists.
    """
    if scan_generation is not None and scan_generation < 1:
        raise StaleStructureScan("Structure scan generation must be positive")
    for name in _locked_names(structure_name, referred_names):
        tx.execute(_STRUCTURE_NAME_LOCK_CYPHER, {"structure_name": name})
    query = _STRUCTURE_PUBLICATION_GUARD_CYPHER + _STRUCTURE_OBSERVATION_ORDER_CYPHER
    params: dict[str, Any] = {
        "project_id": claim.project_id, "host": claim.host,
        "root_key": claim.root_key, "identity_generation": claim.generation,
        "scan_generation": scan_generation, "observation_at": observation_at,
    }
    if structure_name:
        query += (
            _STRUCTURE_NAME_OWNERSHIP_CYPHER
            if rename_check
            else _STRUCTURE_NAME_RIVAL_CYPHER
        )
        params["structure_name"] = structure_name
    query += record_cypher_for(attribution) if record else ""
    if record and attribution is not None:
        params.update(attribution.params())
    rows = tx.execute(query + " RETURN p.project_id AS project_id", params)
    if not rows:
        if structure_name:
            owners = structure_name_owners(tx, structure_name, claim.project_id)
            if owners:
                raise StructureNameOwned(
                    _name_owner_message(structure_name, claim.project_id, owners)
                )
            if rename_check:
                raise_if_structure_renamed(tx, structure_name, claim.project_id)
        if observation_at is not None:
            raise_if_stale_observation(tx, claim.project_id, observation_at)
        raise StaleStructureScan(
            f"Refusing stale structure publication for {claim.project_id}: identity or scan "
            "generation changed. Re-scan before writing."
        )


def writers_holding_identities(neo4j: Any, project_ids: list[str]) -> list[dict[str, Any]]:
    """Writers registered against any of *project_ids*. Diagnostics for a refused transfer."""
    if not project_ids:
        return []
    rows = neo4j.execute(
        """
        MATCH (p:ProjectIdentity) WHERE p.project_id IN $ids
        RETURN p.project_id AS id, coalesce(p.active_writers, []) AS writers
        """,
        {"ids": list(project_ids)},
    )
    now = time.time()
    out = []
    for row in rows:
        for entry in row.get("writers") or []:
            parts = str(entry).split(_SEP)
            started = float(parts[1]) if len(parts) > 1 and parts[1] else now
            out.append(
                {
                    "identity": row.get("id"),
                    "id": parts[0],
                    "age_s": int(now - started),
                    "label": parts[2] if len(parts) > 2 else "",
                }
            )
    return out


def release_structure_writer(neo4j: Any, handle: FenceHandle | None) -> None:
    """Drop a writer's registration from BOTH lists. Best-effort: never fail the write it guarded.

    Both, in one statement. A writer left on the identity's list blocks every future transfer of
    that directory, and one left on the fence's list blocks the migration drain -- so releasing
    half is a slow outage in whichever half was missed. The identity is matched exactly from the
    admission handle and written first, preserving admission's identity-then-fence lock order.
    """
    if handle is None:
        return
    try:
        neo4j.execute(
            """
            MATCH (p:ProjectIdentity {project_id: $project_id})
            SET p.active_writers =
                [w IN coalesce(p.active_writers, []) WHERE NOT w STARTS WITH $prefix],
                p.last_structure_writer_id = $writer_id,
                p.last_structure_write_finished_at = timestamp()
            WITH p
            MATCH (f:StructureWriteFence {id: $fence_id})
            SET f.writers = [w IN coalesce(f.writers, []) WHERE NOT w STARTS WITH $prefix]
            """,
            {
                "fence_id": _FENCE_ID,
                "prefix": f"{handle.writer_id}|",
                "writer_id": handle.writer_id,
                "project_id": handle.project_id,
            },
        )
    except Exception:  # pragma: no cover - releasing must not mask the caller's outcome
        logger.warning("Failed to release structure-write slot %s", handle.writer_id, exc_info=True)


def renew_structure_writer(
    neo4j: _Executor, handle: FenceHandle, *, label: str, claim: IdentityClaim
) -> FenceHandle:
    """Give a writer that is still at work a fresh slot, so a long save never looks abandoned.

    Admits the new slot before it drops the old one: in between, the project always has a writer.
    Raises like :func:`admit_structure_writer`, and *handle* then still holds its slot.
    """
    renewed = admit_structure_writer(neo4j, label=label, claim=claim)
    release_structure_writer(neo4j, handle)
    return renewed


def raise_fence(neo4j: Any, *, reason: str) -> None:
    """Refuse new structure writers. Does NOT wait -- call :func:`drain` after."""
    dialect = dialect_for(neo4j)
    clock = dialect.now("frozen_at")
    params: dict[str, Any] = {"fence_id": _FENCE_ID, "reason": reason}
    params.update(dialect.now_params("frozen_at"))
    neo4j.execute(
        f"""
        MERGE (f:StructureWriteFence {{id: $fence_id}})
          ON CREATE SET f.writers = []
        SET f.frozen = true, f.reason = $reason, f.frozen_at = {clock}
        """,
        params,
    )


def lower_fence(neo4j: Any) -> None:
    """Admit writers again.

    Deliberately a separate, explicit call rather than something a context manager does on the way
    out: if a migration phase failed halfway, lifting the fence resumes writers against a
    half-migrated graph. Whoever lowers it is asserting they know which phase completed.
    """
    neo4j.execute(
        """
        MATCH (f:StructureWriteFence {id: $fence_id})
        SET f.frozen = false, f.reason = null, f.frozen_at = null
        """,
        {"fence_id": _FENCE_ID},
    )


def fence_status(neo4j: Any) -> dict[str, Any]:
    """Current fence state and the writers it is still waiting on."""
    rows = neo4j.execute(
        """
        MATCH (f:StructureWriteFence {id: $fence_id})
        RETURN coalesce(f.frozen, false) AS frozen, f.reason AS reason,
               coalesce(f.writers, []) AS writers
        """,
        {"fence_id": _FENCE_ID},
    )
    if not rows:
        return {"frozen": False, "reason": None, "active": [], "stale": []}
    now = time.time()
    active, stale = [], []
    for entry in rows[0].get("writers") or []:
        parts = str(entry).split("|")
        started = float(parts[1]) if len(parts) > 1 and parts[1] else now
        (stale if now - started > STALE_WRITER_SECONDS else active).append(
            {"id": parts[0], "age_s": int(now - started), "label": parts[2] if len(parts) > 2 else ""}
        )
    return {
        "frozen": bool(rows[0].get("frozen")),
        "reason": rows[0].get("reason"),
        "active": active,
        "stale": stale,
    }
