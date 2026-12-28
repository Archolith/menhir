"""Member list of a namespace erase and the check that holds a retry to it (ADR 0028 decision 6).

A namespace erase deletes with two statements: ``delete_namespace_with_scalar_cascade`` and the
turn purge. This module lets the erase list every node those two would remove
(``list_namespace_members``) and lets a retry delete only when every such node is on that list
(``check_rows`` plus the in-statement gate built by ``gate_cypher``).

One table (``_KEYED_LABELS``) says how a node is identified, and ONE builder
(``identity_cypher``) renders it for both engines. Hashing happens in Python: the raw key is never
stored, logged or put in an exception, because paths and keys can describe erased content.

The selection text is not written here. The namespace delete's selection comes from
``memory_queries_namespace_erase.doomed_selection_cypher`` and the turn purge's from
``turn_evidence_repository_purge.purge_selection_cypher`` (Neo4j) or the Falkor select helpers in
``falkor_backend._turn_evidence_cypher_purge``; the deletes use the same functions.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from menhir.infrastructure.cypher_dialect import NEO4J, CypherDialect

#: Joins the parts of a composite key (the same character the repair keys use).
KEY_SEP = "\u001f"
#: Written for a NULL part of a composite key, so NULL and '' stay different.
NULL_PART = "\u001enull"
#: Stands in for a NULL identity inside a statement (``collect`` drops NULL, which would hide it).
UNIDENTIFIED = "\u001eunidentified"

WATERMARK_LABELS = (
    "ConsolidationWatermark",
    "ScalarConsolidationWatermark",
    "EventConsolidationWatermark",
    "CountingConsolidationWatermark",
)

#: label -> key properties of ``{n}``, tried in order. First match wins, after ``uuid``. A missing
#: or blank (empty / whitespace-only) property counts as absent, so the next one is tried.
_KEYED_LABELS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("TurnEvidence", ("turn_id", "turn_key")),
    ("TypedAssertion", ("assertion_key",)),
    ("TypedAssertionHead", ("source_key",)),
    ("TypedEventAssertion", ("assertion_id",)),
    ("TypedEventAssertionHead", ("source_key",)),
    ("ScalarProjectionRepair", ("repair_key",)),
    ("ViewProjectionRepair", ("repair_key",)),
    ("DerivedRederiveRepair", ("repair_key",)),
    ("AssertionRebind", ("rebind_key",)),
    ("TypedReadMarker", ("marker_key",)),
    ("WorkArtifact", ("artifact_uuid",)),
    ("ArtifactSource", ("source_uuid",)),
    ("OpenQuestion", ("question_uuid",)),
    ("ArtifactDeclaration", ("declaration_uuid",)),
    # Have no uuid, but the erase predicate matches them by their ``group_id``.
    ("EvidencePublicationIntent", ("intent_key",)),
    ("CountingFlagState", ("namespace_key",)),
)

#: Labels whose key is used as written, blank included. ``CountingFlagState`` is keyed by the
#: namespace the counting run was given, and a run over an explicit blank namespace
#: (``namespaces=['']`` -> ``claim_counting_namespace`` -> ``mark_counting_flag_state(create_only=True)``)
#: can write a blank ``namespace_key`` on Neo4j (FalkorDB stores 'default'); treating that as
#: unidentified would make such an erase refuse forever. ``counting_flag_identity`` lists it under
#: the same rule.
_RAW_KEY_LABELS = frozenset({"CountingFlagState"})

#: Locations have no key of their own: owner id + these fields (see ``as_properties()`` of
#: ``ParsedLocation``), NULL written as ``NULL_PART``. Mutable status fields are left out.
_LOCATION_LABELS = ("TodoLocation", "ArtifactLocation")
_LOCATION_FIELDS = ("ordinal", "project", "path", "kind", "line_start", "line_end", "symbol", "raw_segment")

_NAMESPACE_KEY_EXPRESSION = "coalesce({n}.group_id, {n}.namespace, '')"

#: The only labels whose ``operation_id`` can mark a row as this erase's own.
REPAIR_LABELS = ("ScalarProjectionRepair", "ViewProjectionRepair")


def blank_text_cypher(expr: str) -> str:
    """Cypher test: ``expr`` as text is empty or only space, tab, LF or CR.

    FalkorDB's ``trim`` strips spaces only (checked online), so tab, LF and CR are turned into
    spaces first. Neo4j's ``trim`` also strips other Unicode whitespace, so on Neo4j this test is
    true for such text as well; the two engines agree only on space, tab, LF and CR.
    """
    return (
        f"trim(replace(replace(replace(toString({expr}), '\\t', ' '), '\\n', ' '), '\\r', ' ')) = ''"
    )


def _text_or_null(expr: str) -> str:
    """``expr`` as text, or NULL when it is missing or only whitespace. The text is not trimmed."""
    return f"CASE WHEN {expr} IS NULL OR {blank_text_cypher(expr)} THEN null ELSE toString({expr}) END"


def _first_text(exprs: Iterable[str]) -> str:
    """The first of ``exprs`` that is not missing or blank, as text; NULL when none is."""
    rendered = [_text_or_null(e) for e in exprs]
    return rendered[0] if len(rendered) == 1 else f"coalesce({', '.join(rendered)})"


def _location_owner(n: str) -> str:
    """The SMALLEST non-blank owner key of location ``n``: the same text whatever order the owners were made in.

    ``reduce`` over the comprehension, because ``head`` of an unordered list is not stable. The
    pattern sits in the list expression, not in the lambda body (see
    ``tests/infrastructure/test_pattern_comprehension_lambda_guard.py``).
    """
    owners = f"[(o)-[:HAS_LOCATION]->({n}) | {_first_text(['o.uuid', 'o.artifact_uuid'])}]"
    return (
        f"reduce(own_min = null, own_k IN {owners} | "
        "CASE WHEN own_k IS NULL THEN own_min WHEN own_min IS NULL OR own_k < own_min THEN own_k "
        "ELSE own_min END)"
    )


def _location_key(n: str, dialect: CypherDialect = NEO4J) -> str:
    parts = [_location_owner(n)]
    for field in _LOCATION_FIELDS:
        parts.append(f"'{KEY_SEP}'")
        parts.append(f"coalesce(toString({n}.{field}), '{NULL_PART}')")
    return dialect.join_text(parts)


def identity_cypher(var: str = "n", *, dialect: CypherDialect = NEO4J) -> str:
    """The Cypher expression of node ``var``'s identity string, or NULL when it has none.

    ``<kind>|<key>``; ``kind`` is ``uuid``, the label, or ``Watermarks``. Same text on both engines.
    """
    if not var or not var.isidentifier():
        raise ValueError(f"var must be a Cypher identifier, got {var!r}")
    uuid = _text_or_null(f"{var}.uuid")
    uuid_expr = dialect.join_text(["'uuid|'", uuid])
    whens = [f"WHEN {uuid} IS NOT NULL THEN {uuid_expr}"]
    for label, props in _KEYED_LABELS:
        if label in _RAW_KEY_LABELS:
            key = f"toString({var}.{props[0]})"
        else:
            key = _first_text(f"{var}.{prop}" for prop in props)
        head = f"'{label}|'"
        whens.append(f"WHEN {var}:{label} AND {key} IS NOT NULL THEN {dialect.join_text([head, key])}")
    for label in _LOCATION_LABELS:
        owner = _location_owner(var)
        head = f"'{label}|'"
        whens.append(
            f"WHEN {var}:{label} AND {owner} IS NOT NULL THEN "
            f"{dialect.join_text([head, _location_key(var, dialect)])}"
        )
    ns = _NAMESPACE_KEY_EXPRESSION.format(n=var)
    watermark = " OR ".join(f"{var}:{label}" for label in WATERMARK_LABELS)
    watermark_value = (
        f"CASE WHEN {ns} IN ['', '\\u0000null', '::nul::null'] "
        f"THEN 'default' ELSE {ns} END"
    )
    watermark_expr = dialect.join_text(["'Watermarks|'", watermark_value])
    whens.append(f"WHEN {watermark} THEN {watermark_expr}")
    return "CASE " + " ".join(whens) + " ELSE null END"


def member_hash(identity: str) -> str:
    """``<kind>|<sha256 hex of the full identity string>``; the only form that is ever stored."""
    kind = identity.split("|", 1)[0]
    return f"{kind}|{hashlib.sha256(identity.encode('utf-8')).hexdigest()}"


def watermark_identity(namespace: str) -> str:
    """Identity of the consolidation watermarks of a namespace ('' and both null spellings are default)."""
    ns = str(namespace)
    return "Watermarks|" + ("default" if ns in ("", "\u0000null", "::nul::null") else ns)


def counting_flag_identity(namespace: str) -> str:
    """Identity of a namespace's counting flag state (the flag sweep can create it at any time)."""
    return f"CountingFlagState|{namespace}"


def read_marker_identities(turn_ids: Iterable[str]) -> list[str]:
    """Identities of the scalar and event read markers of the given turns."""
    out: list[str] = []
    for turn_id in turn_ids:
        out.append(f"TypedReadMarker|scalar:{turn_id}")
        out.append(f"TypedReadMarker|event:{turn_id}")
    return out


@dataclass(frozen=True)
class NamespaceMembers:
    """Every node a namespace erase's two deletes would remove, as taken at one moment.

    ``node_uuids``: plain uuids. ``graph_members``: ``member_hash`` of every identity, including
    the fixed ones that may not exist yet (watermarks, read markers). ``unidentified``: how many
    nodes had no identity at listing time.
    """

    node_uuids: frozenset[str]
    graph_members: frozenset[str]
    unidentified: int


class ErasureUnlistedMembersError(RuntimeError):
    """A delete would remove a node that is not on the member list, or one with no identity.

    Counts only: keys, paths and namespaces can describe erased content.
    """

    def __init__(self, unlisted: int, unidentified: int) -> None:
        self.unlisted = int(unlisted)
        self.unidentified = int(unidentified)
        super().__init__(
            f"the delete would remove {self.unlisted} unlisted and {self.unidentified} unidentified node(s)"
        )


class ErasureMembersChangedError(RuntimeError):
    """The doomed set kept changing between the check and the delete; an ordinary failure, retry later."""


class MembersGateClosed(Exception):
    """Internal: the delete's gate found a different doomed set and wrote nothing; restart the round."""


def check_rows(
    members: NamespaceMembers,
    rows: Iterable[dict[str, Any]],
    namespaces: Iterable[str],
    op_id: str,
) -> None:
    """Raise ``ErasureUnlistedMembersError`` unless every row and reset namespace is listed.

    A row is ``{"identity", "op"}`` (``op`` only for repair rows). A repair row whose operation id
    starts with ``<op_id>:`` was made by this same erase and counts as listed. Linear in the rows.
    """
    prefix = f"{op_id}:"
    unlisted = unidentified = 0
    for row in rows:
        identity = row.get("identity")
        if identity is None:
            unidentified += 1
            continue
        if member_hash(str(identity)) in members.graph_members:
            continue
        op = row.get("op")
        if op is not None and str(op).startswith(prefix):
            continue
        unlisted += 1
    for ns in namespaces:
        if member_hash(watermark_identity(ns)) not in members.graph_members:
            unlisted += 1
    if unlisted or unidentified:
        raise ErasureUnlistedMembersError(unlisted, unidentified)


def member_rows_cypher(
    imports: str, nodes_expr: str, *, dialect: CypherDialect = NEO4J
) -> str:
    """CALL block: ``member_rows`` = identity/uuid/op of every node in ``nodes_expr``, ordered by identity."""
    return f"""
            CALL {{
                WITH {imports}
                UNWIND {nodes_expr} AS dn
                WITH dn, {identity_cypher('dn', dialect=dialect)} AS identity
                ORDER BY identity
                RETURN collect({{
                    identity: identity,
                    uuid: dn.uuid,
                    op: CASE WHEN {' OR '.join(f'dn:{label}' for label in REPAIR_LABELS)}
                        THEN dn.operation_id ELSE null END
                }}) AS member_rows
            }}"""


def reset_namespaces_cypher(ns_imports: str, namespaces_expr: str) -> str:
    """CALL block: ``reset_namespaces`` = the distinct namespaces, in the engine's own ORDER BY.

    The selections and the gate use this one text, so the order they compare is always the same.
    """
    return f"""CALL {{
                WITH {ns_imports}
                UNWIND {namespaces_expr} AS ns
                WITH DISTINCT ns
                ORDER BY ns
                RETURN collect(ns) AS reset_namespaces
            }}"""


def gate_cypher(
    imports: str, nodes_expr: str, ns_imports: str, namespaces_expr: str, carry: str,
    *, dialect: CypherDialect = NEO4J,
) -> str:
    """The in-statement check: no row (so no later write) unless the doomed set is the listed one.

    Compares the ordered identities of ``nodes_expr`` with ``$expected_identities`` and the ordered
    distinct ``namespaces_expr`` with ``$expected_namespaces``: list equality, linear on both engines.
    A NULL identity becomes ``UNIDENTIFIED`` so it can never equal an expected entry.
    """
    return f"""
            CALL {{
                WITH {imports}
                UNWIND {nodes_expr} AS dn
                WITH dn, coalesce({identity_cypher('dn', dialect=dialect)}, '{UNIDENTIFIED}') AS identity
                ORDER BY identity
                RETURN collect(identity) AS doomed_identities
            }}
            {reset_namespaces_cypher(ns_imports, namespaces_expr)}
            WITH {carry}, doomed_identities, reset_namespaces
            WHERE doomed_identities = $expected_identities
              AND reset_namespaces = $expected_namespaces"""


def split_member_rows(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """``(member rows, namespaces)`` from the single result row of a selection that returns both."""
    if not rows:
        return [], []
    row = rows[0]
    return [dict(r) for r in (row.get("member_rows") or [])], [str(n) for n in (row.get("namespaces") or [])]


def expected_params(rows: list[dict[str, Any]], namespaces: list[str]) -> dict[str, Any]:
    """Parameters of the gate: identities and namespaces exactly as the engine ordered them."""
    return {
        "expected_identities": [str(r["identity"]) for r in rows],
        "expected_namespaces": [str(n) for n in namespaces],
    }


def build_members(
    rows: Iterable[dict[str, Any]],
    namespaces: Iterable[str],
    turn_ids: Iterable[str] = (),
    *,
    extra_namespaces: Iterable[str] = (),
    flag_namespaces: Iterable[str] = (),
) -> NamespaceMembers:
    """Fold selection rows into a ``NamespaceMembers`` and add the fixed-identity members.

    Fixed members (listed whether or not the node exists, because a writer can create it later):
    a watermark per namespace, a read marker pair per turn, a counting flag state per
    ``flag_namespaces`` entry.
    """
    uuids: set[str] = set()
    hashes: set[str] = set()
    unidentified = 0
    for row in rows:
        if row.get("uuid"):
            uuids.add(str(row["uuid"]))
        identity = row.get("identity")
        if identity is None:
            unidentified += 1
        else:
            hashes.add(member_hash(str(identity)))
    for ns in (*namespaces, *extra_namespaces):
        hashes.add(member_hash(watermark_identity(ns)))
    for identity in read_marker_identities(turn_ids):
        hashes.add(member_hash(identity))
    for ns in flag_namespaces:
        hashes.add(member_hash(counting_flag_identity(ns)))
    return NamespaceMembers(frozenset(uuids), frozenset(hashes), unidentified)


def merge_members(*parts: NamespaceMembers) -> NamespaceMembers:
    """Union of member lists (the namespace delete's and the turn purge's)."""
    return NamespaceMembers(
        frozenset().union(*(p.node_uuids for p in parts)),
        frozenset().union(*(p.graph_members for p in parts)),
        sum(p.unidentified for p in parts),
    )
