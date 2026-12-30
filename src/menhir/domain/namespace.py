"""Memory namespace (silo) primitive.

A menhir *namespace* organizes memory by project or purpose and scopes recall to it. It maps 1:1
onto graphiti's native ``group_id`` graph partition (graphiti scopes entity resolution and search
to a node's group_id). Menhir additionally stamps the namespace onto nodes.

**Namespace is not tenancy.** Owner decision 2026-11-15: namespaces are organization and
relevance, not privacy. A recall scoped to one namespace should not surface another namespace's
content, because that content is off-topic, not because the caller may not see it. Tenancy, an
access boundary carried by the verified principal, is a separate concept that Menhir does not
implement yet; until it does, run one instance per trust domain. Helpers here and elsewhere that
say "tenant" (``tenant_scope_cypher``, ``canonical_tenant_cypher``, ``core/tenancy.py``) predate
that decision and mean namespace scope. Do not build an access-control rule on them.

Mapping rules (see Phase 0 evidence in
``.agent/archive/plans/menhir-memory-namespace-isolation-plan.md``):

- ``DEFAULT_NAMESPACE`` ("default") maps to graphiti group_id "" (graphiti's Neo4j default
  group), which is where all pre-existing menhir data already lives -> full backward
  compatibility.
- ``namespace=None`` means "caller did not specify a namespace" and MUST preserve today's
  global behavior: writes land in the default group; reads are NOT filtered (search all
  groups). Isolation is opt-in -- you only get a silo when you pass an explicit namespace.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import Enum, StrEnum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from menhir.infrastructure.cypher_dialect import CypherDialect

# Graphiti's default Neo4j group partition: '' is a real group (get_default_group_id was removed
# in 1.0.1, so the value is stated here).
_GRAPHITI_DEFAULT_GROUP_ID = ""

#: The reserved namespace name for the shared/default silo (existing data lives here).
DEFAULT_NAMESPACE = "default"

#: The one parameter name for the tenancy filter. CF-127 found seven spellings in use
#: ($namespace, $ns, $namespaces, $group_id, $group_ids, $ns_stamped, $namespace_norm); a builder
#: that let callers choose would have made it eight.
_TENANT_PARAM = "tenant_namespaces"

#: Internal ownership evidence on a processing-status snapshot, not a public status field.
EPISODE_RECALL_NAMESPACE_FIELD = "_episode_recall_namespace"

# Mirrors graphiti_core.helpers.validate_group_id's character rule exactly. A namespace
# that fails this becomes an invalid group_id and graphiti rejects it -- but only deep in
# the background enrichment worker, long after the MCP caller that supplied it is gone.
# Checking it here, at write time, turns that into an immediate, visible error instead.
_GROUP_ID_SAFE_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+$")


def normalize_namespace(value: Any) -> str:
    """Resolve any namespace-shaped value to the canonical silo name it denotes.

    CF-150: this was declared three times -- here (as the canonical one, with **no caller outside
    its own module**, see CF-147) and as a private ``_safe_namespace`` in each of
    ``todo_repository`` and ``work_artifact_repository``. All three agreed on every ``str | None``
    input, which is the finding: they agreed, and nothing kept them agreeing.

    Empty, whitespace-only and ``None`` all collapse to :data:`DEFAULT_NAMESPACE`. Case and inner
    whitespace are preserved beyond a strip -- namespaces are stamped through one path, so an exact
    match after coalescing the empty case is the correct normalized comparison.

    ``Any`` rather than ``str | None`` on purpose: this reads values straight off graph nodes, where
    a property is not guaranteed to be a string. The repositories' typed ``str | None`` callers are
    a strict subset and behave identically -- the two former helpers would raise ``AttributeError``
    on a non-string, so nothing that used to work stops working.

    **Not the same function as** :func:`stamped_namespace`. That one answers "what do I write onto a
    node", and today it deliberately passes ``''`` through unchanged (the pre-canonicalization
    spelling; see .agent/plans/menhir-default-namespace-canonicalization.md stage 2). This one
    answers "which silo does this value mean", where ``''`` means the default. Merging them would
    quietly make stage 2 of that plan happen early.
    """
    text = str(value).strip() if value is not None else ""
    return text or DEFAULT_NAMESPACE


def optional_recall_namespace(value: object) -> str | None:
    """Decode explicit default aliases for internal reads, without changing omission policy.

    Keep named inputs exact: this is not endpoint validation and must not turn a padded
    named input into a different partition. A malformed query is never treated as global.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("namespace must be a string or None")
    logical = normalize_namespace(value)
    return DEFAULT_NAMESPACE if logical == DEFAULT_NAMESPACE else value


def timeline_cursor_scope_key(namespace: str | None) -> str:
    """Preserve existing timeline cursor bytes independently of graph read membership.

    The global marker and the historical empty key already ship in cursors. Keep
    them distinct without tying either to a temporarily widened alias list.
    """
    logical = optional_recall_namespace(namespace)
    if logical is None:
        return "*"
    if logical == DEFAULT_NAMESPACE:
        return _GRAPHITI_DEFAULT_GROUP_ID
    return logical


def effective_memory_namespace(namespace: object, group_id: object = None) -> str | None:
    """Decode a hydrated row's explicit stamp, else its legacy partition.

    A malformed stamp is unknown, not permission to fall back to another field.
    Do not infer ownership from absent or padded stored values: intake aliases are not
    evidence of which silo a persisted row belongs to.
    """
    value = group_id if namespace is None else namespace
    if not isinstance(value, str) or value != value.strip():
        return None
    return normalize_namespace(value)


def effective_memory_namespace_cypher(variable: str) -> str:
    """Project memory ownership without the legacy double-NULL default-membership fallback."""
    if not variable or not variable.isidentifier():
        raise ValueError(f"variable must be a Cypher identifier, got {variable!r}")
    return f"coalesce({variable}.namespace, {variable}.group_id)"


def memory_scope_projection_cypher(variable: str) -> str:
    """Internal read projection of the two independent stored ownership fields."""
    # Validate the generated identifier with the same rule as the membership fragment.
    effective_memory_namespace_cypher(variable)
    return f"{variable}.namespace AS namespace_stamp, {variable}.group_id AS namespace_group_id"


def projected_memory_scope(row: Mapping[str, object]) -> str | None:
    """Decode the verified ownership of an internal projection; None never guesses a silo."""
    return effective_memory_namespace(row.get("namespace_stamp"), row.get("namespace_group_id"))


def legacy_scalar_read_scope(namespace: str | None) -> str:
    """Preserve the scalar lane's current single-spelling selection and View-key preference.

    In particular, an omitted scope still reads the default silo (#1183). Do not reuse
    the general recall alias filter here until existing scalar View identities are reconciled.
    """
    return DEFAULT_NAMESPACE if namespace is None else namespace


def recall_group_ids(namespace: str | None) -> list[str] | None:
    """Graphiti retrieval only: look in both default partitions during the read transition."""
    return namespace_spellings(optional_recall_namespace(namespace))


def namespace_spellings(namespace: str | None) -> list[str] | None:
    """Every persisted spelling of *namespace*, for matching a raw node property.

    The December 15 storage plan targets an explicitly stored empty string, without
    changing the logical name. Until writer cutover, legacy data reconciliation and read
    narrowing are complete, both stored spellings represent the same default silo.

    ``:TurnEvidence`` has only a namespace property. Graphiti nodes also have group_id;
    this scoped membership filter is distinct from their single-group write binding.

    ``None`` means no filter, matching the sibling helpers.
    """
    if namespace is None:
        return None
    if namespace in (DEFAULT_NAMESPACE, _GRAPHITI_DEFAULT_GROUP_ID):
        return [DEFAULT_NAMESPACE, _GRAPHITI_DEFAULT_GROUP_ID]
    return [namespace]


class TurnEvidenceKeyFormat(Enum):
    """A historical key-format cohort established by the caller, not inferred here."""

    PRE_NAMESPACE_SCOPING = "pre-namespace-scoping"
    NAMESPACE_SCOPED = "namespace-scoped"


class TurnEvidenceSeedUnavailable(Enum):
    """Why no historical namespace seed candidates can be provided."""

    UNVERIFIED = "unverified"
    UNSUPPORTED = "unsupported"


# Frozen seed strings for the scoped identity format, not live scope/stamp bindings.
_TURN_EVIDENCE_DEFAULT_SEEDS = frozenset(("", "default"))


def turn_evidence_historical_namespace_seeds(
    *,
    key_format: TurnEvidenceKeyFormat | None,
    verified_logical_namespace: str | None,
    repository_namespace: str | None,
    repository_namespace_verified: bool,
) -> frozenset[str] | TurnEvidenceSeedUnavailable:
    """Return unordered namespace seed candidates for the scoped TurnEvidence format.

    The caller supplies trusted evidence of the format, concrete logical silo
    and original repository argument. A verified null argument means an omitted
    or explicitly null namespace; an unverified argument is never an omission.
    A null logical silo provides no concrete scope. This slice only accepts
    plain strings for exact ordinary named silos and the documented default
    seeds; it does not coerce values or call comparison methods on text wrappers.
    No candidate identifies a row, implies a lookup order or sets a write seed.
    """
    if (
        key_format is None or verified_logical_namespace is None
        or repository_namespace_verified is not True
    ):
        return TurnEvidenceSeedUnavailable.UNVERIFIED
    if (
        key_format is not TurnEvidenceKeyFormat.NAMESPACE_SCOPED
        or type(verified_logical_namespace) is not str
    ):
        return TurnEvidenceSeedUnavailable.UNSUPPORTED
    if repository_namespace is not None and type(repository_namespace) is not str:
        return TurnEvidenceSeedUnavailable.UNSUPPORTED
    if verified_logical_namespace == DEFAULT_NAMESPACE:
        if repository_namespace is None or repository_namespace in _TURN_EVIDENCE_DEFAULT_SEEDS:
            return _TURN_EVIDENCE_DEFAULT_SEEDS
    elif (
        repository_namespace == verified_logical_namespace
        and _GROUP_ID_SAFE_PATTERN.fullmatch(verified_logical_namespace)
    ):
        return frozenset((verified_logical_namespace,))
    return TurnEvidenceSeedUnavailable.UNSUPPORTED


#: Watermark key for :TurnEvidence stored with no namespace (pre-#170 writes). Contains NUL, so
#: it can never be a real namespace and never collides with one's watermark.
TURN_EVIDENCE_NULL_NAMESPACE_KEY = "\u0000null"


def turn_evidence_cursor_keys(namespace: str | None) -> list[str]:
    """Watermark keys for every stored spelling of *namespace*'s :TurnEvidence (#170).

    The default silo is stored three ways ('default', '', and no namespace). Each spelling keeps
    its own cursor: rows already processed under one spelling are never replayed, and rows no lane
    ever saw (the namespace-less ones) are never skipped because another spelling's cursor is ahead.
    On FalkorDB the counting lane keeps '' and no-namespace rows on one cursor (#1787).
    """
    if namespace is None or namespace in (DEFAULT_NAMESPACE, _GRAPHITI_DEFAULT_GROUP_ID):
        return [DEFAULT_NAMESPACE, _GRAPHITI_DEFAULT_GROUP_ID, TURN_EVIDENCE_NULL_NAMESPACE_KEY]
    return [namespace]


class TenancyScheme(StrEnum):
    """Which tenancy key a label is partitioned by. There are exactly two, and they are blind to
    each other -- that blindness is CF-127's whole finding.

    ``StrEnum``, not ``class X(str, Enum)``: the latter formats as ``"TenancyScheme.MEMORY"`` under
    ``str()`` and f-strings, which would land inside a Cypher fragment (trap T20).
    """

    #: Memory entities: partitioned by ``namespace`` (menhir's stamp) over ``group_id``
    #: (graphiti's real partition key). Both may be present, absent, or disagree on legacy rows.
    MEMORY = "memory"
    GRAPHITI_GROUP = "graphiti_group"
    NAMESPACE_PROPERTY = "namespace_property"

    #: Structure entities: NOT namespace-partitioned at all. See :func:`tenant_scope_cypher`.
    STRUCTURE = "structure"


def tenant_scope_params(namespace: str | None) -> dict[str, list[str] | None]:
    """The parameter dict that :func:`tenant_scope_cypher`'s fragment expects.

    ``None`` (caller did not scope) yields ``None``, which makes the fragment a no-op -- the
    opt-in isolation contract at the top of this module.
    """
    return {_TENANT_PARAM: namespace_spellings(namespace)}


def graphiti_search_scope_params(group_ids: list[str] | None) -> dict[str, list[str] | None]:
    """Bind logical membership for a returned Graphiti candidate, not its discovery group.

    Keep None, the explicit empty allowlist, and a default group distinct. This does
    not modify the actual Graphiti discovery filter or any writer/lock mapping.
    """
    if group_ids is None:
        return {_TENANT_PARAM: None}
    return {
        _TENANT_PARAM: list(dict.fromkeys(
            alias for group in group_ids for alias in (namespace_spellings(group) or ())
        )),
    }


def verified_memory_scope_cypher(variable: str = "n") -> str:
    """Explicit scopes need a known stamp or legacy group, not the NULL default fallback."""
    scope = tenant_scope_cypher(variable)
    return (
        f"({scope} AND (${_TENANT_PARAM} IS NULL OR "
        f"{variable}.namespace IS NOT NULL OR {variable}.group_id IS NOT NULL))"
    )


def tenant_scope_cypher(
    variable: str = "n", *, scheme: TenancyScheme = TenancyScheme.MEMORY, always_scoped: bool = False
) -> str:
    """One Cypher predicate for "this row belongs to the caller's silo" (CF-127).

    "Tenant" in the name means namespace scope, not an access boundary (see the module docstring).

    CF-127 counted 107 hand-written tenancy predicates across 23 files in seven parameter
    spellings, with no shared helper -- while the OTHER cross-cutting Cypher concern
    (``non_structural_memory_cypher``) had exactly the named, imported, reusable predicate this
    one lacked. Four separately-filed bugs (CF-104, CF-106, CF-63, CF-126) are the same omission
    by four different authors, each of whom had to independently remember that scoping is needed,
    which of two keys applies, and which spelling the surrounding file uses.

    **The fragment is a no-op when unscoped, on purpose.** It reads
    ``($tenant_namespaces IS NULL OR ...)``, so a caller ALWAYS includes it and passes ``None``
    for the unscoped case. "Forgot to add the predicate" is the failure this exists to prevent,
    so the predicate must not be the thing you can forget.

    ``always_scoped=True`` drops the ``IS NULL`` arm, for a caller that includes the predicate only
    when it has a scope: that arm keeps both databases from using the property's index. A ``None``
    parameter then matches nothing instead of everything.

    **It matches BOTH persisted spellings of the default silo, which the existing idiom does
    not.** ``coalesce(n.namespace, n.group_id, 'default')`` -- the spelling at
    ``correlation_queries.py:147`` -- returns ``''`` for a legacy row with no ``namespace`` and
    ``group_id = ''``, because ``''`` is not NULL and coalesce never reaches its default. Compared
    against ``'default'`` that is FALSE, so it misses every such row; there are 33,442 of them on
    this deployment. Comparing against :func:`namespace_spellings` instead makes both spellings
    match, which is also what keeps this correct while the ``''`` -> ``'default'`` migration is
    only partly applied.

    Raises for :attr:`TenancyScheme.STRUCTURE` rather than returning a fragment. Structure
    entities wear the same ``:Entity`` label but are **deliberately a single shared silo**, keyed
    on ``(structure_project, structure_path)`` and written with ``group_id = ''`` and no
    ``namespace`` at all (owner ruling 2026-08-21). Handing back a namespace predicate for them
    would silently match nothing; handing back an empty string would look like "no scoping needed
    here" at every call site. Refusing makes the contract arrive at the moment an author assumes
    otherwise.

    **Known residual of that ruling, unfixed and deliberate:** because the MERGE identity is
    ``(structure_project, structure_path)`` with no tenancy component, two callers scanning
    differently-named repositories that share a directory basename still overwrite each other's
    ``content``, ``name`` and ``structure_role``.
    """
    if scheme is TenancyScheme.STRUCTURE:
        raise ValueError(
            "structure entities are a single shared silo keyed on (structure_project, "
            "structure_path); they carry no namespace to scope on. Filter on structure_project "
            "instead, and see tenant_scope_cypher's docstring for why this refuses."
        )
    if not variable or not variable.isidentifier():
        raise ValueError(f"variable must be a Cypher identifier, got {variable!r}")
    if scheme is TenancyScheme.MEMORY:
        silo = f"coalesce({variable}.namespace, {variable}.group_id, '')"
    else:
        # Strict property-only selectors do not infer tenancy from another property.
        attribute = "group_id" if scheme is TenancyScheme.GRAPHITI_GROUP else "namespace"
        silo = f"{variable}.{attribute}"
    if always_scoped:
        return f"{silo} IN ${_TENANT_PARAM}"
    return f"(${_TENANT_PARAM} IS NULL OR {silo} IN ${_TENANT_PARAM})"


def same_memory_scope_params() -> dict[str, list[str] | None]:
    """The known default spellings independently of caller scope (including global)."""
    return {"default_silo_spellings": namespace_spellings(DEFAULT_NAMESPACE)}


def same_memory_scope_cypher(
    left: str, right: str, *, dialect: CypherDialect, right_scheme: TenancyScheme = TenancyScheme.MEMORY
) -> str:
    """Compare positively identified silo owners on a persisted read join.

    Named owners compare exactly. Only the two recognized physical aliases may
    differ. Never infer ownership for missing, padded, or non-string fields.
    TurnEvidence callers must select NAMESPACE_PROPERTY (no fallback).
    """
    lhs = effective_memory_namespace_cypher(left)
    rhs = effective_memory_namespace_cypher(right)
    if right_scheme is TenancyScheme.NAMESPACE_PROPERTY:
        rhs = f"{right}.namespace"
    elif right_scheme is not TenancyScheme.MEMORY:
        raise ValueError("same-memory scope requires memory or namespace-only ownership")
    # Guard the argument itself: Falkor may evaluate expressions in unchosen CASE branches.
    lhs_checked = f"trim(CASE WHEN {dialect.is_string_not_null(lhs)} THEN {lhs} ELSE NULL END)"
    rhs_checked = f"trim(CASE WHEN {dialect.is_string_not_null(rhs)} THEN {rhs} ELSE NULL END)"
    return (
        f"({lhs} = {lhs_checked} AND {rhs} = {rhs_checked} AND "
        f"({lhs} = {rhs} OR "
        f"({lhs} IN $default_silo_spellings AND {rhs} IN $default_silo_spellings)))"
    )


def adjacency_write_scope_cypher(*, dialect: CypherDialect) -> str:
    """Which matched ``(a)-[r]->(b)`` a scoped recall may reinforce.

    Both endpoints in scope, and the relationship in scope or a legacy unstamped one whose
    endpoints share a silo. Only this namespace part matches ``fetch_adjacency_pairs``, which
    also drops unstamped relationships and filters on lifecycle and erasure state. Bind
    :func:`tenant_scope_params` and :func:`same_memory_scope_params`.
    """
    return (
        f"{verified_memory_scope_cypher('a')} AND {verified_memory_scope_cypher('b')} "
        f"AND ({verified_memory_scope_cypher('r')} "
        "OR (r.namespace IS NULL AND r.group_id IS NULL "
        f"AND {same_memory_scope_cypher('a', 'b', dialect=dialect)}))"
    )


def silo_key_cypher(variable: str = "n") -> str:
    """Cypher for node *variable*'s silo key: the ``EvidenceNamespaceFence.namespace_key`` an
    erasure of that node locks (``namespace``, else ``group_id``, trimmed; blank is the default).

    A writer that must serialize with a node's erasure locks the fence this names.
    """
    if not variable or not variable.isidentifier():
        raise ValueError(f"variable must be a Cypher identifier, got {variable!r}")
    v = variable
    return (
        f"CASE WHEN trim(toString(coalesce({v}.namespace, {v}.group_id, ''))) = '' "
        f"THEN '{DEFAULT_NAMESPACE}'"
        f" ELSE trim(toString(coalesce({v}.namespace, {v}.group_id))) END"
    )


def tenant_scope_prefilter_cypher(variable: str = "n") -> str:
    """An index-friendly SUPERSET of :func:`tenant_scope_cypher` (menhir #171).

    Returns ``({v}.namespace IN $tenant_namespaces OR {v}.group_id IN $tenant_namespaces)``.
    Unlike :func:`tenant_scope_cypher` this fragment is NOT the tenancy decision: it is a
    superset used only so the query planner can seek the existing ``:Episodic(namespace)`` and
    ``:Episodic(group_id)`` RANGE indexes instead of filtering every node with the unindexable
    ``coalesce`` form. ``tenant_scope_cypher`` still decides membership and must always appear
    alongside it; this fragment never replaces it. Callers must only use it when the namespace
    is scoped (:func:`tenant_scope_params` not None); it shares the same ``$tenant_namespaces``
    parameter and the same identifier validation as :func:`tenant_scope_cypher`.
    """
    if not variable or not variable.isidentifier():
        raise ValueError(f"variable must be a Cypher identifier, got {variable!r}")
    return (
        f"({variable}.namespace IN ${_TENANT_PARAM} OR {variable}.group_id IN ${_TENANT_PARAM})"
    )


def namespace_to_group_id(namespace: str | None) -> str:
    """Translate a menhir namespace to the graphiti ``group_id`` used on WRITE.

    Both ``None`` (unspecified) and ``DEFAULT_NAMESPACE`` resolve to graphiti's default group
    ("") so unspecified writes behave exactly as before. Any other value is used verbatim.
    """
    if namespace is None or namespace == DEFAULT_NAMESPACE:
        return _GRAPHITI_DEFAULT_GROUP_ID
    return namespace


def namespace_to_group_ids(namespace: str | None) -> list[str] | None:
    """Translate a menhir namespace to the graphiti ``group_ids`` filter used on READ.

    - ``None`` -> ``None`` (no filter; search every group -- preserves current behavior).
    - ``DEFAULT_NAMESPACE`` -> ``[""]`` (only the default silo).
    - other -> ``[namespace]`` (only that silo).
    """
    if namespace is None:
        return None
    if namespace == DEFAULT_NAMESPACE:
        return [_GRAPHITI_DEFAULT_GROUP_ID]
    return [namespace]


def edge_create_scope_params(namespace: str | None) -> dict[str, str | list[str]]:
    """Bind an explicitly supplied, valid write scope; missing is never the default."""
    if namespace is None or not isinstance(namespace, str) or namespace_group_id_error(namespace):
        return {"edge_write_namespace": "", "edge_write_namespaces": []}
    return {
        "edge_write_namespace": stamped_namespace(namespace),
        "edge_write_namespaces": namespace_spellings(namespace) or [],
    }


def edge_create_namespace_cypher(*participants: str) -> str:
    """Stamp a new edge only when every participant agrees with the explicit operation scope.

    A missing stamp can be backed by a stored group, not by a double-NULL default.
    When both fields exist, both must be in scope to rule out conflicting ownership.
    This expression belongs on CREATE, never on a retry/upsert over a pre-existing edge.
    """
    if not participants or any(not v.isidentifier() for v in participants):
        raise ValueError("edge scope requires one or more Cypher variable names")
    check = " AND ".join(
        f"({v}.namespace IS NOT NULL OR {v}.group_id IS NOT NULL) "
        f"AND ({v}.namespace IS NULL OR {v}.namespace IN $edge_write_namespaces) "
        f"AND ({v}.group_id IS NULL OR {v}.group_id IN $edge_write_namespaces)"
        for v in participants
    )
    return f"CASE WHEN {check} THEN $edge_write_namespace ELSE null END"


def namespace_group_id_error(namespace: str | None) -> str | None:
    """Return an error message if *namespace* cannot become a valid graphiti group_id.

    Returns ``None`` when the namespace is empty, ``DEFAULT_NAMESPACE``, or otherwise
    safe. Callers at the MCP boundary (e.g. ``add_memory``) should check this before
    queuing a write, so a bad namespace fails immediately instead of silently queuing
    and only surfacing as a ``GroupIdValidationError`` in the background enrichment
    worker -- long after the caller who supplied it is gone.
    """
    if not namespace or namespace == DEFAULT_NAMESPACE:
        return None
    if _GROUP_ID_SAFE_PATTERN.fullmatch(namespace):
        return None
    stripped = namespace.strip()
    if stripped != namespace and (not stripped or _GROUP_ID_SAFE_PATTERN.fullmatch(stripped)):
        return (
            f"namespace {namespace!r} has surrounding whitespace; namespaces are matched "
            f"exactly. Did you mean {stripped or DEFAULT_NAMESPACE!r}?"
        )
    return (
        f"namespace {namespace!r} must contain only alphanumeric characters, dashes, "
        "or underscores (it becomes the graphiti group_id on write). Did you mean to "
        "pass this as bootstrap_scope instead?"
    )


def stamped_namespace(namespace: str | None) -> str:
    """The value to stamp onto menhir nodes as the defense-in-depth ``namespace`` property.

    Unspecified writes are stamped as ``DEFAULT_NAMESPACE`` so the property is always present
    on new data; absence of the property on legacy nodes is treated as the default silo by
    readers.
    """
    if namespace is None or namespace == DEFAULT_NAMESPACE:
        return DEFAULT_NAMESPACE
    return namespace
