""":ProjectIdentity -- the durable binding from a project id to the one directory that owns it.

CF-257 phase 1. The filesystem primitive (``O_CREAT|O_EXCL`` in :mod:`menhir.domain.project_id_file`)
stops two ids being minted for one directory. It cannot stop the opposite -- **one id appearing in
two directories** -- which is what copying, restoring or rsyncing a tree produces.

**Why the composite key constraint cannot catch that.** ``(structure_project_id, structure_path)``
uniqueness is satisfied perfectly by a copied tree: the paths are identical, so both roots MERGE
onto the same nodes and the graph looks consistent while two directories quietly share one silo --
and ``root_path`` is last-writer-wins, so even the witness is destroyed. That is the original
collision, rebuilt underneath the fix for it.

So the binding is separate state with its own constraints, established by a compare-and-set on
every scan.

Two uniqueness rules, and they protect opposite directions:

``project_id IS UNIQUE``
    One node per identity. Makes ``MERGE`` on the id a compare-and-set.

``(bound_host, root_key) IS UNIQUE``
    **One active identity per directory, per host.** Without it, a transfer left the previous
    identity ALSO naming the root, so two ids claimed one directory and a later file loss resolved
    to whichever the lookup happened to return first. Host is part of the key because a path is not
    unique across machines -- that is the whole reason identity is a minted id rather than a path --
    so ``/srv/app`` on two hosts are two projects and must not contend.

**Retirement nulls ``root_key``.** Verified on Neo4j 5.26.21: a composite uniqueness constraint does
not apply to a node with NULL in any constrained property. That is normally the trap that lets bad
rows escape a constraint; here it is the mechanism, and it is load-bearing, so it is asserted by
test rather than assumed. It also makes the constraint safe to create over existing unstamped
bindings, which carry no ``root_key`` and are therefore not covered until something stamps them.

**The Python rival check is for the error message; the constraint is the enforcement.** Reading the
rivals and then writing cannot be atomic across two statements, so a concurrent claimer can appear
in between. The constraint rejects that at commit. The pre-write check exists because a raw
``ConstraintValidationFailed`` does not tell an operator which directory is contested by which id,
and because it still catches rivals that predate the backfill and so carry no ``root_key``.

**A conflict disables the identity for BOTH roots, including the incumbent.** Refusing only the
newcomer would leave the already-bound directory writing happily into a silo now known to be
ambiguous, and the operator would learn about it whenever something else broke. Marking the
identity conflicted stops both and surfaces the decision immediately.

That is deliberately NOT what happens when two ids contend for one DIRECTORY. There, only the
newcomer is wrong: the incumbent's silo is unambiguous, and poisoning it would break a working
project on the strength of a stray identity file. One id in two directories makes a silo
ambiguous; two ids on one directory makes a claim wrong. Different damage, different remedy.
"""

from __future__ import annotations

import os
import socket
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from menhir.domain.project_identity import normalize_project_root_path
from menhir.domain.remote_host import REMOTE_HOST_PREFIX, remote_host


def _host() -> str:
    try:
        return socket.gethostname().casefold()
    except OSError:  # pragma: no cover
        return ""


__all__ = [
    "IdentityBindingConflict",
    "IdentityRootContested",
    "BindingState",
    "RootBinding",
    "PROJECT_IDENTITY_CONSTRAINT",
    "PROJECT_IDENTITY_ROOT_CONSTRAINT",
    "PROJECT_IDENTITY_CONSTRAINTS",
    "ensure_binding_constraint",
    "bind_project_identity",
    "binding_for_root",
    "NestedTarget",
    "resolve_nested_repos",
    "nested_links_wrong",
    "root_binding",
    "read_binding",
    "clear_conflict",
    "root_key_for",
    "binding_host",
    "remote_host",
    "REMOTE_HOST_PREFIX",
]

PROJECT_IDENTITY_CONSTRAINT = (
    "CREATE CONSTRAINT project_identity_id_unique IF NOT EXISTS "
    "FOR (p:ProjectIdentity) REQUIRE p.project_id IS UNIQUE"
)

#: One ACTIVE binding per (host, normalized root). Retired bindings null `root_key` and so fall
#: outside it -- see the module docstring.
PROJECT_IDENTITY_ROOT_CONSTRAINT = (
    "CREATE CONSTRAINT project_identity_root_unique IF NOT EXISTS "
    "FOR (p:ProjectIdentity) REQUIRE (p.bound_host, p.root_key) IS UNIQUE"
)

PROJECT_IDENTITY_CONSTRAINTS = (
    PROJECT_IDENTITY_CONSTRAINT,
    PROJECT_IDENTITY_ROOT_CONSTRAINT,
)


class IdentityBindingConflict(RuntimeError):
    """One project id was presented from two different directories."""


class IdentityRootContested(RuntimeError):
    """One directory was claimed by two different project ids on the same host."""


@dataclass(frozen=True)
class BindingState:
    project_id: str
    canonical_root_path: str
    state: str  # "bound" | "conflicted" | "superseded"
    #: Bumped every time this identity CLAIMS a directory. A scan settles under one generation and
    #: must still hold it when it writes; see :class:`~menhir.infrastructure.structure_write_fence.
    #: IdentityClaim`. Without it, transferring a root away and back would let a scan settled
    #: before the round trip write as though nothing had happened -- the state and root checks both
    #: pass, and only the generation records that the directory changed hands in between.
    claim_generation: int = 0


@dataclass(frozen=True)
class RootBinding:
    """The active identity for one directory on this host, and what it recorded about it."""

    project_id: str
    claim_generation: int
    #: The checkout's ``origin`` when it was bound (``""`` = none). ``None`` = a binding recorded
    #: before repositories were, whose only proof of checkout was the legacy identity file.
    repository: str | None


def root_key_for(root_path: str) -> str:
    """The normalized directory key a binding claims. Also the second half of the root constraint."""
    return normalize_project_root_path(root_path)


def binding_host() -> str:
    """This host's identity for binding purposes. Exposed so tests can pin it explicitly."""
    return _host()


def _is_constraint_violation(exc: Exception) -> bool:
    code = getattr(exc, "code", "") or ""
    return "ConstraintValidationFailed" in str(code) or "already exists with label" in str(exc)


def ensure_binding_constraint(neo4j: Any) -> None:
    """Create both uniqueness constraints if absent.

    Separate from :func:`bind_project_identity` so a migration can assert them up front and fail
    before writing anything, rather than discovering mid-run that the guarantee is missing. Also
    invoked from the phase-1 schema bootstrap, because a constraint that only a migration script
    creates is one a fresh deployment does not have.
    """
    for statement in PROJECT_IDENTITY_CONSTRAINTS:
        neo4j.execute(statement, {})


def _active_rivals(
    neo4j: Any, *, project_id: str, root_key: str, host: str
) -> list[str]:
    """Other active identities claiming this (host, root), by root_key OR recorded path.

    Both, because they cover different eras: `root_key` is the constrained column, and
    `canonical_root_path` is all a binding written before the backfill has. Matching only the
    former would report "no rival" for exactly the rows the constraint also cannot see.

    Normalisation happens in Python, not Cypher. Comparing separator-insensitively in Cypher needs
    an escaped backslash literal, which is easy to get subtly wrong and impossible to notice: a
    mis-escaped pattern simply matches nothing, and "no rival" reads as "clear to proceed" -- a
    silent wrong answer of exactly the kind CF-258 records elsewhere.
    """
    rows = neo4j.execute(
        """
        MATCH (p:ProjectIdentity)
        WHERE coalesce(p.state, 'bound') = 'bound'
          AND p.bound_host = $host
          AND p.project_id <> $project_id
        RETURN p.project_id AS id, p.canonical_root_path AS root, p.root_key AS root_key
        """,
        {"host": host, "project_id": project_id},
    )
    rivals = []
    for row in rows:
        claimed = str(row.get("root_key") or "")
        if not claimed and row.get("root"):
            claimed = root_key_for(str(row["root"]))
        if claimed and claimed == root_key:
            rivals.append(str(row.get("id")))
    return rivals


def bind_project_identity(
    neo4j: Any,
    *,
    project_id: str,
    root_path: str,
    rebind: bool = False,
    resolve_conflict: bool = False,
    publication_pending: bool = False,
    repository: str | None = None,
    host: str | None = None,
) -> BindingState:
    """Bind *project_id* to *root_path* on *host* (default: this server's host), or raise.

    *repository* is the checkout's ``origin`` (``""`` for none). It is recorded on a new binding,
    on every transfer, and on a binding that predates it, so a later scan can tell the same
    checkout from a different repository cloned into the same directory.

    ``rebind`` is a TRANSFER: the caller has operator authority and is saying this directory
    continues (or newly becomes) that project. It supersedes whatever active binding currently
    claims the directory. Without ``rebind`` a contested directory is refused.

    Both `adopt` and `new` are transfers. `new` was previously not one, so minting a fresh id for
    a directory left the old identity still claiming it -- two active bindings for one root, and
    the erosion this constraint exists to stop. ``resolve_conflict`` is narrower than ``rebind``:
    only operator adoption and :func:`clear_conflict` set it, authorizing the transfer statement
    itself to clear conflict evidence while claiming the named root.
    """
    host = host or _host()
    root_key = root_key_for(root_path)

    if rebind:
        return _transfer(
            neo4j,
            project_id=project_id,
            root_path=root_path,
            root_key=root_key,
            host=host,
            resolve_conflict=resolve_conflict,
            publication_pending=publication_pending,
            repository=repository,
        )

    # A brand-new id stamps `root_key` on create, so the root constraint is the FIRST thing that
    # sees a contested directory -- before any Python check runs. That ordering is what makes the
    # refusal safe under concurrency, and it means the raw violation has to be translated here:
    # a `ConstraintValidationFailed` naming two internal node ids tells an operator nothing about
    # which directory is contested.
    try:
        rows = neo4j.execute(
            """
            MERGE (p:ProjectIdentity {project_id: $project_id})
              ON CREATE SET p.canonical_root_path = $root_path,
                            p.state = 'bound',
                            p.bound_at = datetime(),
                            p.bound_host = $host,
                            p.root_key = $root_key,
                            p.bound_repository = $repository,
                            p.claim_generation = 1
            FOREACH (_ IN CASE WHEN $publication_pending THEN [1] ELSE [] END |
                SET p.publication_pending = true,
                    p.publication_pending_host = $host,
                    p.publication_pending_root_key = $root_key,
                    p.publication_pending_generation = coalesce(p.claim_generation, 0),
                    p.publication_pending_at = datetime())
            RETURN p.canonical_root_path AS bound_root, coalesce(p.state, 'bound') AS state,
                   p.bound_host AS bound_host, p.root_key AS root_key,
                   coalesce(p.claim_generation, 0) AS claim_generation
            """,
            {
                "project_id": project_id,
                "root_path": root_path,
                "host": host,
                "root_key": root_key,
                "publication_pending": publication_pending,
                "repository": repository,
            },
        )
    except Exception as exc:
        if not _is_constraint_violation(exc):
            raise
        incumbent = binding_for_root(neo4j, root_path, host=host)
        raise IdentityRootContested(
            f"{root_path} is already bound on {host!r} to project id {incumbent or '<unknown>'}, "
            f"but {project_id} was presented for it. Only one identity may own a directory. "
            f"Nothing was changed. Transfer deliberately with an operator-tier identity_action, "
            f"or re-scan without an identity_action to use the directory's current identity."
        ) from exc
    if not rows:  # pragma: no cover - MERGE always returns a row
        raise IdentityBindingConflict(f"could not bind {project_id}")

    bound_root = str(rows[0].get("bound_root") or "")
    state = str(rows[0].get("state") or "bound")
    bound_host = rows[0].get("bound_host")
    stamped_key = rows[0].get("root_key")

    if state == "conflicted":
        raise IdentityBindingConflict(
            f"Project id {project_id} is marked CONFLICTED: it was presented from more than one "
            f"directory. No root may write under it until an operator resolves the conflict "
            f"(adopt one root and mint a fresh id for the other). Recorded root: {bound_root}."
        )

    if state == "superseded":
        raise IdentityBindingConflict(
            f"Project id {project_id} was SUPERSEDED: this directory was transferred to another "
            f"identity. Re-scan without an identity_action to pick up the current one, or transfer "
            f"it back explicitly with an operator-tier identity_action."
        )

    host_conflict = bool(bound_host) and bound_host != host
    root_conflict = root_key_for(bound_root) != root_key
    if host_conflict or root_conflict:
        # Disable it for the incumbent too -- see the module docstring.
        neo4j.execute(
            """
            MATCH (p:ProjectIdentity {project_id: $project_id})
            SET p.state = 'conflicted',
                p.conflicting_root_path = $root_path,
                p.conflicting_bound_host = $host,
                p.conflicted_at = datetime()
            """,
            {"project_id": project_id, "root_path": root_path, "host": host},
        )
        difference = (
            f"host {bound_host!r}" if host_conflict else f"root {bound_root}"
        )
        raise IdentityBindingConflict(
            f"Project id {project_id} is bound to {difference} but was presented from host "
            f"{host!r}, root {root_path}. Both are now refused: an id in two checkouts re-creates "
            "exactly the collision this identity scheme removes, and letting the incumbent "
            "continue would hide it. Give one of them a fresh identity."
        )

    rivals = _active_rivals(neo4j, project_id=project_id, root_key=root_key, host=host)
    if rivals:
        raise IdentityRootContested(
            f"{root_path} is already bound on {host!r} to project id {rivals[0]}, but "
            f"{project_id} was presented for it. Only one identity may own a directory. The "
            f"incumbent is left intact: transfer deliberately with an operator-tier "
            f"identity_action, or re-scan without one to use the directory's current identity."
        )

    if not bound_host or stamped_key != root_key:
        # A binding written before the root constraint existed, or one whose recorded path was
        # normalised differently. Stamping it is what brings it UNDER the constraint; until then
        # it is invisible to the very rule that protects it.
        try:
            neo4j.execute(
                """
                MATCH (p:ProjectIdentity {project_id: $project_id})
                WHERE coalesce(p.state, 'bound') = 'bound'
                SET p.bound_host = $host,
                    p.root_key = $root_key,
                    p.canonical_root_path = $root_path
                """,
                {
                    "project_id": project_id,
                    "root_path": root_path,
                    "host": host,
                    "root_key": root_key,
                },
            )
        except Exception as exc:
            if not _is_constraint_violation(exc):
                raise
            raise IdentityRootContested(
                f"{root_path} was claimed by another identity on {host!r} while {project_id} was "
                f"being bound to it. Refused rather than allowing two active bindings for one "
                f"directory. Re-run the scan; if it persists, an operator must choose."
            ) from exc

    if repository is not None:
        # Only fills a gap: a recorded repository is changed by an operator transfer, never here.
        neo4j.execute(
            """
            MATCH (p:ProjectIdentity {project_id: $project_id})
            WHERE coalesce(p.state, 'bound') = 'bound' AND p.bound_repository IS NULL
            SET p.bound_repository = $repository
            """,
            {"project_id": project_id, "repository": repository},
        )

    # The generation is deliberately NOT touched on this path. An ordinary re-scan re-binds the
    # same identity to the same directory; bumping there would invalidate a concurrent writer of
    # the SAME identity that had done nothing wrong. Stamping a legacy row leaves it absent, which
    # reads as 0 -- stable, so a scan that settled at 0 can still write at 0.
    return BindingState(
        project_id=project_id,
        canonical_root_path=root_path,
        state="bound",
        claim_generation=int(rows[0].get("claim_generation") or 0),
    )


def _transfer(
    neo4j: Any,
    *,
    project_id: str,
    root_path: str,
    root_key: str,
    host: str,
    resolve_conflict: bool = False,
    publication_pending: bool = False,
    repository: str | None = None,
) -> BindingState:
    """Retire every other active claim on this (host, root) and claim it, in ONE statement.

    One statement is one transaction. Retiring in one and claiming in another leaves a window in
    which the directory has no owner (a concurrent scan mints a third identity into it) or two
    (the claim fails and the retirement stands). Verified on Neo4j 5.26.21: two concurrent
    executions of this statement do not both commit -- the loser fails on lock contention or the
    root constraint, and exactly one active binding remains.

    **A transfer is refused while any registered structure writer could be writing this root.**
    An earlier version recorded that window as an accepted assumption -- "last-writer-wins among
    authorised callers" -- which was true of the BINDINGS and false of the data. Transfer X
    succeeds, transfer Y supersedes X, and X's already-settled scan then writes minutes later
    under a superseded identity, carrying the per-project stale prune into a silo that directory
    no longer owns. Last-writer-wins for a pointer does not make a delayed write through the old
    pointer safe.

    So the writer registry is consulted IN THIS STATEMENT, contending on the same
    `:StructureWriteFence` singleton that admission locks, and an entry that cannot be proven
    irrelevant blocks. Two operators may still transfer in sequence; what they cannot do is
    transfer out from under a writer that is already admitted, and a writer whose claim was
    superseded before it was admitted is refused there.

    The remaining ordering is genuinely benign: two transfers with no writer in flight serialise
    and the later wins, and any scan settled under the earlier one is refused at admission by its
    claim generation rather than by this check.
    """
    conflicted = neo4j.execute(
        """
        MATCH (p:ProjectIdentity {project_id: $project_id})
        WHERE coalesce(p.state, 'bound') = 'conflicted'
        RETURN p.project_id AS id
        """,
        {"project_id": project_id},
    )
    if conflicted and not resolve_conflict:
        raise IdentityBindingConflict(
            f"Project id {project_id} is marked CONFLICTED and cannot be transferred until an "
            f"operator resolves it by naming the root to keep."
        )

    # Which rivals to retire is decided in Python, for the normalisation reason in
    # :func:`_active_rivals` -- but the retirement and the claim are ONE statement, so a rival
    # that appears after this read does not slip through: it holds the same (host, root_key), the
    # constraint rejects the claim, and the whole statement -- retirement included -- rolls back.
    rival_ids = _active_rivals(neo4j, project_id=project_id, root_key=root_key, host=host)
    from menhir.infrastructure.structure_write_fence import writers_holding_identities

    # Every identity whose writers this transfer could invalidate: the incumbents losing the
    # directory, AND the target -- which may be mid-write against the root it is leaving.
    lock_ids = sorted({*rival_ids, project_id})
    try:
        rows = neo4j.execute(
            """
            MATCH (n:ProjectIdentity) WHERE n.project_id IN $lock_ids
            SET n.last_transfer_probe = timestamp()
            WITH collect(n) AS locked
            WITH locked,
                 reduce(c = 0, x IN locked | c + size(coalesce(x.active_writers, []))) AS held,
                 [x IN locked WHERE x.project_id IN $rival_ids] AS rivals,
                 any(x IN locked WHERE x.project_id = $project_id
                     AND coalesce(x.state, 'bound') = 'conflicted') AS target_conflicted
            WHERE held = 0 AND ($resolve_conflict OR NOT target_conflicted)
            FOREACH (o IN rivals |
                SET o.previous_root_key = o.root_key,
                    o.root_key = null,
                    o.state = 'superseded',
                    o.superseded_by = $project_id,
                    o.superseded_at = datetime(),
                    o.publication_pending = null,
                    o.publication_pending_host = null,
                    o.publication_pending_root_key = null,
                    o.publication_pending_generation = null,
                    o.publication_pending_at = null)
            WITH size(rivals) AS retired
            MERGE (p:ProjectIdentity {project_id: $project_id})
              ON CREATE SET p.bound_at = datetime()
            WITH retired, p, coalesce(p.claim_generation, 0) + 1 AS next_generation
            SET p.previous_root_path = p.canonical_root_path,
                p.canonical_root_path = $root_path,
                p.state = 'bound',
                p.bound_host = $host,
                p.root_key = $root_key,
                p.bound_repository = coalesce($repository, p.bound_repository),
                p.rebound_at = datetime(),
                p.claim_generation = next_generation,
                p.conflicting_root_path = CASE WHEN $resolve_conflict
                                              THEN null ELSE p.conflicting_root_path END,
                p.conflicting_bound_host = CASE WHEN $resolve_conflict
                                               THEN null ELSE p.conflicting_bound_host END,
                p.conflicted_at = CASE WHEN $resolve_conflict THEN null ELSE p.conflicted_at END,
                p.publication_pending = CASE WHEN $publication_pending THEN true ELSE null END,
                p.publication_pending_host = CASE WHEN $publication_pending THEN $host ELSE null END,
                p.publication_pending_root_key = CASE WHEN $publication_pending
                                                      THEN $root_key ELSE null END,
                p.publication_pending_generation = CASE WHEN $publication_pending
                                                        THEN next_generation ELSE null END,
                p.publication_pending_at = CASE WHEN $publication_pending
                                                THEN datetime() ELSE null END
            RETURN retired, p.claim_generation AS claim_generation
            """,
            {
                "project_id": project_id,
                "root_path": root_path,
                "host": host,
                "root_key": root_key,
                "rival_ids": rival_ids,
                "lock_ids": lock_ids,
                "resolve_conflict": resolve_conflict,
                "publication_pending": publication_pending,
                "repository": repository,
            },
        )
    except Exception as exc:
        if not _is_constraint_violation(exc):
            raise
        raise IdentityRootContested(
            f"{root_path} was claimed concurrently on {host!r} while transferring it to "
            f"{project_id}. Nothing was changed. Re-issue the transfer."
        ) from exc

    if not rows:
        conflicted_now = neo4j.execute(
            """
            MATCH (p:ProjectIdentity {project_id: $project_id})
            WHERE coalesce(p.state, 'bound') = 'conflicted'
            RETURN p.project_id AS id
            """,
            {"project_id": project_id},
        )
        if conflicted_now and not resolve_conflict:
            raise IdentityBindingConflict(
                f"Project id {project_id} is marked CONFLICTED and cannot be transferred until "
                f"an operator resolves it by naming the root to keep."
            )
        # `WHERE held = 0` filtered the row out, so nothing after it ran: no retirement, no claim.
        # Only `last_transfer_probe` was written, and that is an inert timestamp -- the price of
        # taking the lock before reading the value the decision depends on.
        blockers = writers_holding_identities(neo4j, lock_ids)
        detail = (
            ", ".join(
                f"{b['id']} on {b['identity']} ({b['label'] or 'unlabelled'}, {b['age_s']}s)"
                for b in blockers
            )
            or "a writer that was released between the refusal and this diagnostic"
        )
        raise IdentityRootContested(
            f"Refusing to transfer {root_path} on {host!r} to {project_id}: a structure writer is "
            f"registered against an identity this transfer would invalidate, and could be "
            f"mid-write. Nothing was changed. Blocking writers: {detail}. Wait for it to finish "
            f"and re-issue. An entry that persists is an abandoned slot from a killed process -- "
            f"clear it deliberately after confirming the process is gone; an old timestamp is not "
            f"proof that a process stopped writing."
        )

    return BindingState(
        project_id=project_id,
        canonical_root_path=root_path,
        state="bound",
        claim_generation=int(rows[0].get("claim_generation") or 0),
    )


def binding_for_root(neo4j: Any, root_path: str, *, host: str | None = None) -> str | None:
    """The project id already bound to *root_path* ON THIS HOST, or None.

    The host is part of the match on purpose. A path alone is not a unique identity -- two
    machines can carry the same folder layout, which is the reason identity is a minted id rather
    than a path at all. But the same path on the SAME host, already bound, is not ambiguous: it is
    this checkout, and asking an operator to confirm it every time would mean 60 decisions after
    the backfill and an unattended watcher that refreshes nothing until they are made.

    *host* defaults to this server's; a remote caller passes its :func:`remote_host`.
    """
    host = host or _host()
    rows = neo4j.execute(
        """
        MATCH (p:ProjectIdentity)
        WHERE coalesce(p.state, 'bound') = 'bound'
          AND p.bound_host = $host
        RETURN p.project_id AS id, p.canonical_root_path AS root, p.root_key AS root_key
        """,
        {"host": host},
    )
    # Path normalisation happens in Python, not Cypher -- see :func:`_active_rivals`.
    target = root_key_for(root_path)
    for row in rows:
        claimed = str(row.get("root_key") or "")
        if not claimed and row.get("root"):
            claimed = root_key_for(str(row["root"]))
        if claimed and claimed == target:
            return str(row["id"])
    return None


class _GraphReader(Protocol):
    def execute(self, query: str, params: dict[str, Any], /) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class NestedTarget:
    """What a nested repository folder resolves to on the publishing host."""

    child_id: str | None
    child_name: str | None
    same_root_ids: tuple[str, ...]


def resolve_nested_repos(
    neo4j: _GraphReader,
    root_path: str,
    rel_paths: Iterable[str],
    *,
    host: str,
) -> dict[str, NestedTarget]:
    """Resolve each nested folder to the project identity bound at that folder on *host*.

    One read of every ProjectIdentity that holds a root, across all hosts, with its project row
    (if any), so root keys and host matching happen in Python as in :func:`binding_for_root`. A
    conflicted identity still holds its root, but a bound one there wins. Where a folder links
    to another checkout, an identity at that checkout wins over one left at the folder's own
    path. Empty *rel_paths* returns {} without reading.
    """
    paths = list(dict.fromkeys(rel_paths))
    if not paths:
        return {}
    rows = neo4j.execute(
        """
        MATCH (p:ProjectIdentity)
        WHERE coalesce(p.state, 'bound') <> 'superseded'
        OPTIONAL MATCH (row:Entity {
            structure_project_id: p.project_id,
            structure_path: '.',
            structure_role: 'project'
        })
        RETURN p.project_id AS id, p.root_key AS root_key,
               p.canonical_root_path AS root, p.bound_host AS host,
               coalesce(p.state, 'bound') AS state,
               row.structure_project AS structure_project
        """,
        {},
    )
    by_key: dict[str, dict[str, tuple[str, str | None, bool]]] = {}
    for row in rows:
        claimed = str(row.get("root_key") or "")
        if not claimed and row.get("root"):
            claimed = root_key_for(str(row["root"]))
        if not claimed:
            continue
        project_id = str(row["id"])
        by_key.setdefault(claimed, {})[project_id] = (
            str(row.get("host") or ""),
            None
            if row.get("structure_project") is None
            else str(row["structure_project"]),
            row.get("state") == "conflicted",
        )
    umbrella_key = root_key_for(root_path)
    targets: dict[str, NestedTarget] = {}
    for rel_path in paths:
        folder = f"{root_path.rstrip('/')}/{rel_path}"
        bound = dict(by_key.get(root_key_for(folder), {}))
        if host == binding_host():
            # Required because ingest binds a checkout at its real path, and the nested folder may
            # be a symlink or junction to it. Only this host can follow the link.
            real_key = root_key_for(os.path.realpath(folder))
            # A link back to the umbrella, or to a folder above it, is not a child.
            holds_umbrella = f"{umbrella_key}/".startswith(f"{real_key.rstrip('/')}/")
            at_real = {} if holds_umbrella else by_key.get(real_key, {})
            if any(row_host == host for row_host, _, _ in at_real.values()):
                # The folder's own path can still hold the identity of a checkout it replaced.
                bound = {key: value for key, value in bound.items() if value[0] != host}
            bound.update(at_real)
        same_root_ids = tuple(sorted(bound))
        on_host = [project_id for project_id in same_root_ids if bound[project_id][0] == host]
        child_id = min(on_host, key=lambda key: (bound[key][2], key), default=None)
        child_name = None if child_id is None else bound[child_id][1]
        targets[rel_path] = NestedTarget(child_id, child_name, same_root_ids)
    return targets


def nested_links_wrong(
    neo4j: _GraphReader, umbrella_name: str, targets: dict[str, NestedTarget]
) -> bool:
    """True when the umbrella's stored CONTAINS_REPO links disagree with *targets*.

    One read of the umbrella's links, each link target's project id, and whether a
    ProjectIdentity that is not superseded holds that id. Empty *targets* returns False without reading.
    """
    if not targets:
        return False
    rows = neo4j.execute(
        """
        MATCH (umbrella:Entity {
            structure_project: $umbrella,
            structure_path: '.',
            structure_role: 'project'
        })
        OPTIONAL MATCH (umbrella)-[link:CONTAINS_REPO]->(child:Entity)
        OPTIONAL MATCH (bound:ProjectIdentity {project_id: child.structure_project_id})
        WHERE coalesce(bound.state, 'bound') <> 'superseded'
        RETURN link.rel_path AS rel_path,
               child.structure_project_id AS child_id,
               bound IS NOT NULL AS target_bound
        """,
        {"umbrella": umbrella_name},
    )
    links: dict[str, list[tuple[str | None, bool]]] = {}
    for row in rows:
        rel_path = row.get("rel_path")
        if rel_path is None:
            continue
        child = row.get("child_id")
        links.setdefault(str(rel_path), []).append(
            (None if child is None else str(child), bool(row.get("target_bound")))
        )
    for rel_path, target in targets.items():
        found = links.get(rel_path, [])
        if target.child_id and target.child_name:
            if not any(child == target.child_id for child, _ in found):
                return True
            if any(child != target.child_id for child, _ in found):
                return True
        for child, bound in found:
            if bound and child not in target.same_root_ids:
                return True
    return False


def root_binding(neo4j: Any, root_path: str, *, host: str | None = None) -> RootBinding | None:
    """The active binding for *root_path* on this host, with its generation and repository.

    The authority for an ordinary scan: identity lives only in the graph, never in the checkout.
    Same host/path matching as :func:`binding_for_root`.
    """
    host = host or _host()
    rows = neo4j.execute(
        """
        MATCH (p:ProjectIdentity)
        WHERE coalesce(p.state, 'bound') = 'bound'
          AND p.bound_host = $host
        RETURN p.project_id AS id, p.canonical_root_path AS root, p.root_key AS root_key,
               coalesce(p.claim_generation, 0) AS claim_generation,
               p.bound_repository AS repository
        """,
        {"host": host},
    )
    target = root_key_for(root_path)
    for row in rows:
        claimed = str(row.get("root_key") or "")
        if not claimed and row.get("root"):
            claimed = root_key_for(str(row["root"]))
        if claimed and claimed == target:
            repository = row.get("repository")
            return RootBinding(
                project_id=str(row["id"]),
                claim_generation=int(row.get("claim_generation") or 0),
                repository=None if repository is None else str(repository),
            )
    return None


def read_binding(neo4j: Any, project_id: str) -> BindingState | None:
    rows = neo4j.execute(
        """
        MATCH (p:ProjectIdentity {project_id: $project_id})
        RETURN p.canonical_root_path AS root, coalesce(p.state, 'bound') AS state
        """,
        {"project_id": project_id},
    )
    if not rows:
        return None
    return BindingState(
        project_id=project_id,
        canonical_root_path=str(rows[0].get("root") or ""),
        state=str(rows[0].get("state") or "bound"),
    )


def clear_conflict(neo4j: Any, *, project_id: str, keep_root_path: str) -> BindingState:
    """Operator resolution: re-bind a conflicted identity to one root.

    Deliberately requires naming the root to keep. There is no "just clear it" -- the whole point
    of the conflicted state is that the system cannot tell which directory is the real one.

    Routed through :func:`_transfer` so resolution obeys the same one-identity-per-directory rule
    as every other claim: resolving onto a directory another identity now owns is itself a
    transfer, and doing it with a bare SET would reintroduce the second active binding.
    """
    host = _host()
    return _transfer(
        neo4j,
        project_id=project_id,
        root_path=keep_root_path,
        root_key=root_key_for(keep_root_path),
        host=host,
        resolve_conflict=True,
    )
