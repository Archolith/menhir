"""Central merge-eligibility policy (remediation plan Phase 3, section 4).

ONE decision function, used by both the service-level classifier and the final mutation-time
precondition, so a stale discovery result or a direct repository call cannot bypass the policy.
The function is pure: it maps already-gathered node signals to an allow/deny with a STABLE reason
code. Gathering the signals from Neo4j is the repository's job; deciding is this module's.

Option A semantics (owner-approved 2026-07-13): fresh entities are stamped ``scope='SESSION'`` with
NO ``freshness`` property, and only promotion sets ``freshness='ACTIVE'`` (see episode_stamping and
consolidation_queries.promote_to_persistent). A literal "ACTIVE and PERSISTENT for both" gate would
veto essentially every correlation-time auto-merge. So this policy is pure TIGHTENING: it hard-vetoes
the states that actually risk data loss or identity corruption, while treating unstamped freshness as
ACTIVE and allowing SESSION alongside PERSISTENT.

Hard vetoes:
  - either node missing (stale discovery)
  - same uuid (a node cannot absorb itself)
  - ineligible role: structural, path-shaped, View/instrumentation, or canonical-self node
  - namespace mismatch (never merge identities across silos)
  - previously unmerged: either node's ``restored_from_merge`` names the other, or a node in the
    other's ``merged_from`` lineage (an operator split them; the journal half of this veto is
    checked by MergeCoordinator, which owns the journal, and is pair-exact)
  - COMPRESSED or GONE freshness (must be rehydrated through the lifecycle path first)
  - PROMOTED scope (operator-curated ground truth is merge-immune)
  - any scope other than SESSION or PERSISTENT (CANDIDATE, null, blank, unknown)
  - user_flagged (user-protected)
  - memory_retired (frozen by retire_memory until restored)
  - a protected conflict state (pending_llm_review / unresolved)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from menhir.domain.namespace import normalize_namespace
from menhir.domain.recall_visibility import memory_retired_cypher
from menhir.domain.retention import source_retention_protected_cypher

if TYPE_CHECKING:
    from menhir.infrastructure.cypher_dialect import CypherDialect


# Stable reason codes. These are contract surface -- telemetry, tests, and operator tooling key on
# them, so do not rename without updating those. ELIGIBLE is the single allow value.
ELIGIBLE = "ELIGIBLE"
NODE_MISSING = "NODE_MISSING"
SAME_UUID = "SAME_UUID"
INELIGIBLE_ROLE = "INELIGIBLE_ROLE"
NAMESPACE_MISMATCH = "NAMESPACE_MISMATCH"
NON_ACTIVE_FRESHNESS = "NON_ACTIVE_FRESHNESS"
PROMOTED_SCOPE = "PROMOTED_SCOPE"
UNMERGEABLE_SCOPE = "UNMERGEABLE_SCOPE"
USER_FLAGGED = "USER_FLAGGED"
SOURCE_RETENTION_PROTECTED = "SOURCE_RETENTION_PROTECTED"
PROTECTED_CONFLICT = "PROTECTED_CONFLICT"
MEMORY_RETIRED = "MEMORY_RETIRED"
PREVIOUSLY_UNMERGED = "PREVIOUSLY_UNMERGED"
#: An operator recorded keep_separate for this pair (or across the two merged trees). Unlike the
#: eligibility vetoes above, this decision is read from the durable pair-decision store, not the
#: graph, so it lives in merge_coordinator's gates -- but the code sits here beside its sibling
#: PREVIOUSLY_UNMERGED because both are "an operator already ruled on this split" refusals.
KEPT_SEPARATE = "KEPT_SEPARATE"

#: Freshness values that hard-veto a merge. Retained because the reason code and its telemetry
#: are named for them, and because the veto message reports which value offended.
_VETOED_FRESHNESS = frozenset({"COMPRESSED", "GONE"})
#: Freshness values a merge may proceed under: ACTIVE, and unstamped (Option A treats a node with
#: no freshness property as ACTIVE). Stated as an ALLOWLIST rather than as "not COMPRESSED and not
#: GONE" so that a future `FreshnessState` value is refused by default instead of silently
#: becoming mergeable -- merging DETACH-DELETEs the absorbed node, so the unknown case must fail
#: closed. Today the two forms describe the same set: `FreshnessState` is exactly
#: {ACTIVE, COMPRESSED, GONE}.
_MERGEABLE_FRESHNESS = frozenset({"ACTIVE", ""})
#: The only scopes a merge may touch (trim/upper-normalized). Anything else -- CANDIDATE, null,
#: blank, unknown -- is refused, so the merge's "higher scope wins" rank only ever sees these two.
_MERGEABLE_SCOPES = frozenset({"SESSION", "PERSISTENT"})
#: conflict_status values that mark a node as under active review (see domain.models.ConflictStatus).
_PROTECTED_CONFLICT_STATES = frozenset({"pending_llm_review", "unresolved"})


#: Parameter names the emitted mutation predicate binds. The repository must supply these.
MUTABLE_PREDICATE_PARAMS: dict[str, Any] = {
    "mergeable_freshness": sorted(_MERGEABLE_FRESHNESS),
    "mergeable_scopes": sorted(_MERGEABLE_SCOPES),
    "protected_conflict_states": sorted(_PROTECTED_CONFLICT_STATES),
}


def mutable_eligibility_cypher(
    survivor: str = "survivor", absorbed: str = "absorbed", *, native: bool
) -> str:
    """Emit the mutation-time form of the MUTABLE predicates decided above (CF-47).

    The mutation has to repeat these -- another writer can change freshness, scope, flag,
    conflict state or namespace between the preflight and the write, and the guard must be inside
    the statement that writes. What it must NOT do is restate them independently, which is what it
    used to. Two hand-written copies of one rule disagreed in four places:

    | predicate | Python | Cypher |
    |---|---|---|
    | freshness | `.upper()` then veto COMPRESSED/GONE | exact `IN ['ACTIVE']` |
    | scope | `.upper() == 'PROMOTED'` | exact `<> 'PROMOTED'` |
    | conflict | `.strip().lower()` then membership | exact membership |
    | namespace | `normalize_namespace` | `coalesce(namespace, group_id, 'default')` |

    Emitting the Cypher from the same constants is what makes them one rule rather than two that
    happen to agree today. Editing `_MERGEABLE_FRESHNESS` or `_PROTECTED_CONFLICT_STATES` now
    changes both sides at once, which is the only version of this that stays fixed.

    **Where the two disagreed, the stricter side wins.** Merging DETACH-DELETEs the absorbed
    node, so a predicate that cannot decide must refuse:

    - scope and conflict: Python normalized and Cypher did not, so the Cypher admitted a
      lowercase `promoted` and a `' Unresolved'`. Normalization moves into the Cypher, which
      NARROWS it. A PROMOTED node is merge-immune by policy; case is not consent.
    - freshness: Cypher was the stricter one, admitting only ACTIVE-or-null. It stays that way
      here. Note the register's worked example -- `freshness = 'STALE'` passing preflight and
      being dropped at mutation -- is not reachable: `FreshnessState` is exactly
      {ACTIVE, COMPRESSED, GONE}, so there is no fourth value for the two rules to differ on.
      The reachable divergence was always the normalization one, which is what this fixes.

    `normalize_namespace` and the Cypher's namespace expression are left as they are and are
    already equivalent in practice: the gather query at `correlation_queries.py:148` projects
    `coalesce(n.namespace, n.group_id, 'default')` into the very field `normalize_namespace`
    then strips. Namespace is the load-bearing tenancy boundary, so it is not restructured as a
    side effect of this fix.

    The returned fragment is a constant with no caller-controlled interpolation: `survivor` and
    `absorbed` are Cypher variable names chosen by this codebase, never user input.

    ``native`` emits the FalkorDB form of the retired and retention terms (pattern comprehensions
    instead of ``EXISTS {}``). FalkorDB evaluates those in a ``RETURN``/``WITH`` projection but
    not inside ``WHERE`` (measured on 4.22, not re-checked on 6.4), so a caller must project the fragment and filter on the result (#1215).
    """
    clauses = []
    for var in (survivor, absorbed):
        clauses.extend(
            _node_mutable_clauses(
                var,
                retired=memory_retired_cypher(
                    var, protection_checked_by_caller=True, native=native
                ),
                source_retention=source_retention_protected_cypher(var, native=native),
            )
        )
    clauses.append(
        f"coalesce({survivor}.namespace, {survivor}.group_id, 'default')"
        f" = coalesce({absorbed}.namespace, {absorbed}.group_id, 'default')"
    )
    return "\n              AND ".join(clauses)


def _node_mutable_clauses(
    var: str, *, retired: str, source_retention: str | None
) -> list[str]:
    """The mutable-eligibility clauses for one node variable, in emission order.

    ``retired`` and ``source_retention`` are the terms already rendered for the engine.
    """
    clauses = [
        f"coalesce({var}.is_self, false) = false",
        f"toLower(trim(coalesce({var}.entity_role, ''))) <> 'self'",
        f"toLower(trim(coalesce({var}.entity_role, ''))) <> 'inferred_self'",
        f"{var}.self_tier IS NULL",
        f"toUpper(trim(coalesce({var}.freshness, 'ACTIVE'))) IN $mergeable_freshness",
        f"toUpper(trim(coalesce({var}.scope, ''))) <> 'PROMOTED'",
        f"toUpper(trim(coalesce({var}.scope, ''))) IN $mergeable_scopes",
        f"coalesce({var}.user_flagged, false) = false",
        f"NOT {retired}",
    ]
    if source_retention is not None:
        clauses.append(f"NOT {source_retention}")
    clauses.append(
        f"NOT toLower(trim(coalesce({var}.conflict_status, ''))) IN $protected_conflict_states"
    )
    return clauses


def single_node_mutable_cypher(var: str, *, dialect: CypherDialect) -> str:
    """The per-variable clauses of ``mutable_eligibility_cypher`` without the retention clause."""
    return "\n              AND ".join(
        _node_mutable_clauses(
            var,
            retired=memory_retired_cypher(
                var, protection_checked_by_caller=True, native=dialect.native
            ),
            source_retention=None,
        )
    )


@dataclass(frozen=True)
class NodeSignals:
    """The material state of one merge participant, read from the graph.

    ``ineligible_role`` folds structural/path-shaped/View detection into one boolean at read time
    (the repository owns that Cypher); the policy stays a pure mapping.
    """

    uuid: str
    exists: bool
    ineligible_role: bool
    namespace: str
    freshness: str | None
    scope: str | None
    user_flagged: bool
    conflict_status: str | None
    source_retention_protected: bool = False
    memory_retired: bool = False
    #: Survivor uuid stamped by an unmerge restore (``restore_merge_snapshot``); None if never restored.
    restored_from_merge: str | None = None
    #: Every uuid this node has absorbed, transitively (a merge appends the absorbed node's own lineage).
    merged_from: tuple[str, ...] = ()


@dataclass(frozen=True)
class MergeEligibility:
    """The eligibility decision. ``allowed`` iff ``reason_code == ELIGIBLE``.

    ``survivor_lineage`` / ``absorbed_lineage`` carry each node's transitive ``merged_from`` set PLUS
    the node's own uuid, and are filled on ALLOWED results only. They let the coordinator ask the
    durable pair-decision store whether an operator kept two sub-identities of these trees apart,
    without a second graph read: the same single read that decided eligibility already gathered them.
    Empty on a veto -- a refused pair never reaches the lineage gate.
    """

    allowed: bool
    reason_code: str
    diagnostics: dict[str, Any] = field(default_factory=dict)
    survivor_lineage: tuple[str, ...] = ()
    absorbed_lineage: tuple[str, ...] = ()


def _veto(reason: str, **diag: Any) -> MergeEligibility:
    return MergeEligibility(allowed=False, reason_code=reason, diagnostics=diag)


def evaluate(survivor: NodeSignals, absorbed: NodeSignals) -> MergeEligibility:
    """Decide whether ``absorbed`` may be merged into ``survivor``.

    Predicates are checked in a fixed priority so the reported reason is deterministic and the most
    fundamental failure wins (existence before state). The FIRST failing predicate is reported.
    """
    # 1. Both nodes must still exist -- discovery may be stale.
    missing = [n.uuid for n in (survivor, absorbed) if not n.exists]
    if missing:
        return _veto(NODE_MISSING, missing=missing)

    # 2. A node cannot absorb itself.
    if survivor.uuid == absorbed.uuid:
        return _veto(SAME_UUID, uuid=survivor.uuid)

    # 3. Neither node may be structural, path-shaped, or a View/instrumentation node.
    role_ineligible = [n.uuid for n in (survivor, absorbed) if n.ineligible_role]
    if role_ineligible:
        return _veto(INELIGIBLE_ROLE, ineligible=role_ineligible)

    # 4. Identities never merge across namespaces.
    if normalize_namespace(survivor.namespace) != normalize_namespace(absorbed.namespace):
        return _veto(
            NAMESPACE_MISMATCH,
            survivor_namespace=normalize_namespace(survivor.namespace),
            absorbed_namespace=normalize_namespace(absorbed.namespace),
        )

    # 4b. An operator unmerge split this pair (#939). The restore stamps the restored node with
    #     the survivor it came out of; re-merging the pair would undo the operator's decision. The
    #     other node's merged_from lineage counts too: once that survivor has itself been absorbed,
    #     its content lives in the node that absorbed it.
    unmerged_from = [
        n.uuid for n, other in ((survivor, absorbed), (absorbed, survivor))
        if n.restored_from_merge
        and str(n.restored_from_merge) in (other.uuid, *other.merged_from)
    ]
    if unmerged_from:
        return _veto(PREVIOUSLY_UNMERGED, restored=unmerged_from, source="node")

    # 5. Only ACTIVE or unstamped may merge (Option A). COMPRESSED/GONE must be rehydrated first.
    #    An allowlist, not a veto list: the comment here used to say "null/ACTIVE allowed" while
    #    the code allowed everything except two values, and the mutation allowed only ACTIVE --
    #    which is how preflight came to say allowed while the write silently abstained (CF-47).
    bad_freshness = [
        (n.uuid, n.freshness) for n in (survivor, absorbed)
        if str(n.freshness or "").strip().upper() not in _MERGEABLE_FRESHNESS
    ]
    if bad_freshness:
        return _veto(NON_ACTIVE_FRESHNESS, offenders=bad_freshness)

    # 6. PROMOTED nodes are operator-curated and merge-immune.
    # `.strip()` alongside `.upper()`, and the same trim in the emitted Cypher: a PROMOTED node
    # is operator-curated and merge-immune by policy, so neither case nor stray whitespace is
    # consent to merge it (CF-47).
    promoted = [
        n.uuid for n in (survivor, absorbed)
        if str(n.scope or "").strip().upper() == "PROMOTED"
    ]
    if promoted:
        return _veto(PROMOTED_SCOPE, promoted=promoted)

    # 7. User-flagged nodes are protected.
    flagged = [n.uuid for n in (survivor, absorbed) if n.user_flagged]
    if flagged:
        return _veto(USER_FLAGGED, flagged=flagged)

    # 7b. A retired memory is frozen: it neither survives nor is absorbed until restored.
    retired = [n.uuid for n in (survivor, absorbed) if n.memory_retired]
    if retired:
        return _veto(MEMORY_RETIRED, retired=retired)

    # 8. A currently flagged source episode protects every entity it produced.
    source_protected = [
        n.uuid for n in (survivor, absorbed) if n.source_retention_protected
    ]
    if source_protected:
        return _veto(SOURCE_RETENTION_PROTECTED, protected=source_protected)

    # 9. Nodes under active conflict review must not be silently merged.
    conflicted = [
        (n.uuid, n.conflict_status) for n in (survivor, absorbed)
        if str(n.conflict_status or "").strip().lower() in _PROTECTED_CONFLICT_STATES
    ]
    if conflicted:
        return _veto(PROTECTED_CONFLICT, conflicted=conflicted)

    # 10. Only SESSION or PERSISTENT may merge: the survivor takes the higher of the two, which is
    #     undefined for CANDIDATE, null, blank or unknown scope. Same normalization as the Cypher.
    bad_scope = [
        (n.uuid, n.scope) for n in (survivor, absorbed)
        if str(n.scope or "").strip().upper() not in _MERGEABLE_SCOPES
    ]
    if bad_scope:
        return _veto(UNMERGEABLE_SCOPE, offenders=bad_scope)

    return MergeEligibility(
        allowed=True,
        reason_code=ELIGIBLE,
        # Each node's own uuid plus everything it has absorbed. The node itself is included so a
        # keep_separate row naming THIS node is caught by the same lineage read.
        survivor_lineage=(survivor.uuid, *survivor.merged_from),
        absorbed_lineage=(absorbed.uuid, *absorbed.merged_from),
    )
