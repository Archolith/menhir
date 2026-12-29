"""One place for the Cypher that differs between Neo4j 5 and FalkorDB 4.22 (#1216, #1158).

Write a query once and render each construct below through the dialect of the repository that
runs it (``dialect_for(repo)``). Every renderer here returns an expression or a label list, except
``remove_keys`` and ``keep_only_keys``, which return a write fragment (both are in the erasure
copier registry); a write stays inside the function the registry names.

Each construct is checked on both engines by ``tests/infrastructure/test_cypher_dialect_live.py``
(FalkorDB 4.22.1 via FalkorDBLite 0.11.0; Neo4j 5.26). The upstream FalkorDB reports for each gap
are tracked in #1217.

Constructs with a renderer:

======================  ==============================  ======================================
construct               Neo4j                           FalkorDB 4.22
======================  ==============================  ======================================
element identity        ``elementId(x)``                ``toString(id(x))``
current instant         ``datetime()``                  ``$<param>`` bound to the encoded instant
bound instant           ``datetime($<param>)``          ``$<param>`` bound to the encoded instant
bound instant value     the value as given              the encoded instant (``instant_value``)
now plus or minus secs  ``datetime() + duration(..)``   ``$<param>`` bound to the encoded instant
stored instant type     ``x IS :: ZONED DATETIME ...``  same type test as string (validate shape separately)
string type check       ``x IS :: STRING NOT NULL``     ``x IS NOT NULL AND typeOf(x) = 'String'``
dynamic label set       ``:$($param)``                  validated literal labels
string or NULL          ``toStringOrNull(x)``           ``toString(x)`` (NULL in, NULL out)
anchored regex match    ``x =~ $<param>``               ``size(string.matchRegEx(x, $<param>)) > 0``
stored vector           ``x`` (a list of floats)        ``vecf32(x)``
vector or NULL          ``x`` (a list or NULL)          ``CASE`` around ``vecf32(x)``
cosine similarity       ``vector.similarity.cosine(x, y)``  ``(2 - vec.cosineDistance(x, vecf32(y))) / 2``
text join               ``a + b + ...``                 guarded ``string.join(CASE..END, '')``
remove known keys       ``FOREACH`` over ``keys(x)``    static ``REMOVE x.`a`, x.`b```
keep only known keys    ``FOREACH`` over ``keys(x)``    ``SET x = {`a`: x.`a`, ...}``
======================  ==============================  ======================================

``remove_keys`` and ``keep_only_keys`` cover the two dynamic-key patterns whose keys are known
in advance: the keys to drop, or the keys to keep (plus a prefix on Neo4j, the listed prefixed
keys on FalkorDB). The map replace keeps labels, and a missing key is not created.

Differences with no renderer, because the query's shape has to change, not one expression:

* ``EXISTS { MATCH ... }`` and ``COUNT { ... }``: FalkorDB has neither, and a pattern
  comprehension cannot stand in inside ``WHERE`` (it can in a ``WITH``/``RETURN`` projection).
  Project the comprehension first, then filter on the projected value.
* dynamic relationship types (``-[:$(expr)]->``): group the rows by type in Python and emit one
  block per type, with each type passed through ``literal_identifier``.
* the general dynamic property key (``SET x[k] = v``, or ``REMOVE x[k]`` over keys not known in
  advance): FalkorDB has no form that picks the key at run time, so there is still no renderer.
  Read the keys first, then use ``remove_keys`` or ``keep_only_keys``.
* plain ``DELETE n`` on a node that still has relationships: Neo4j refuses, FalkorDB detaches.
  Do not rely on the refusal as a guard.
* ``x IN a + b``: FalkorDB reads it as ``(x IN a) + b``, a list that ``WHERE`` takes as true, so
  the filter matches every row. Write ``x IN (a + b)``.

Shapes FalkorDB 6 gets wrong, which a shared query must avoid (found on 6.4.1; Neo4j runs all
of them correctly):

* Subquery width: a ``CALL { ... }`` body, and every ``WITH`` segment inside it, must carry at
  least as many variables as the row around the ``CALL``. Otherwise a filter in the body can run
  before the step that binds its variable ("Variable X not found"). Import and carry the whole
  outer row, or pack the outer row into one list first.
* Split match: ``WITH``/``UNWIND``, then ``MATCH (n ...)`` on its own, then a ``MATCH`` that
  travels from ``n``, silently loses the incoming rows. Put both patterns in one ``MATCH``, or a
  ``WITH`` between them.
* A pattern list (pattern comprehension) filtered on its relationship, such as
  ``[(a)-[r]->(b) WHERE type(r) = $t | ...]``, can come back empty when another pattern list
  shares its projection. Lists filtered only on nodes are not affected. Give the
  relationship-filtered list its own ``WITH``. ``tests/infrastructure/test_falkor_query_shapes.py``
  checks this and the split match across ``src/menhir``.

Not differences (checked live, do not adapt): a ``;`` inside a ``//`` comment, and
``NOT x IN list`` precedence and NULL handling, behave the same on both engines.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal


__all__ = [
    "FALKOR",
    "NEO4J",
    "CypherDialect",
    "dialect_for",
    "literal_identifier",
]

_CYPHER_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PARAM_NAME = _CYPHER_IDENTIFIER


def literal_identifier(name: str) -> str:
    """A label or relationship type as a backticked Cypher literal, refusing anything else.

    Values that reach query text this way can come from stored data (a merge snapshot), so only
    plain identifiers pass: nothing that could close the backticks or inject Cypher.
    """
    if not isinstance(name, str) or not _CYPHER_IDENTIFIER.fullmatch(name):
        raise ValueError(f"refusing an unsafe graph identifier: {name!r}")
    return f"`{name}`"


def _plain_identifier(name: str) -> str:
    """``name`` back when it is a plain identifier, for interpolation into query text."""
    if not isinstance(name, str) or not _CYPHER_IDENTIFIER.fullmatch(name):
        raise ValueError(f"refusing an unsafe graph identifier: {name!r}")
    return name


def _falkor_now() -> str:
    """The current instant in FalkorDB's stored spelling.

    Equal to ``falkor.encode_instant(datetime.now(UTC))`` (an aware UTC datetime's ISO form),
    written out here because this module cannot import ``falkor``. A test pins the two together.
    """
    return datetime.now(UTC).isoformat()


def _param(name: str) -> str:
    if not _PARAM_NAME.fullmatch(name):
        raise ValueError(f"not a Cypher parameter name: {name!r}")
    return name


_STRING_LITERAL = re.compile(r"'(?:[^'\\]|\\.)*'")
_COALESCE_LITERAL = re.compile(r"coalesce\(.+,\s*'(?:[^'\\]|\\.)*'\)", re.DOTALL)


def _provably_non_null(expr: str) -> bool:
    """True when ``expr`` is a quoted string literal or ``coalesce(..., '<literal>')``."""
    text = expr.strip()
    return bool(_STRING_LITERAL.fullmatch(text) or _COALESCE_LITERAL.fullmatch(text))


@dataclass(frozen=True)
class CypherDialect:
    """The Cypher forms one engine accepts. Use ``NEO4J``, ``FALKOR`` or ``dialect_for``."""

    engine: Literal["neo4j", "falkor"]

    @property
    def native(self) -> bool:
        """True for FalkorDB: the name the ``native=`` switches in domain helpers use."""
        return self.engine == "falkor"

    def element_id(self, variable: str) -> str:
        """A string identity for a node or relationship.

        On FalkorDB ``id()`` is an integer that may be reused after a delete, so compare it only
        within one statement, never store it.
        """
        if self.native:
            return f"toString(id({variable}))"
        return f"elementId({variable})"

    def now(self, param: str = "now") -> str:
        """The current instant. On FalkorDB, bind ``now_params(param)`` with the query."""
        return f"${_param(param)}" if self.native else "datetime()"

    def now_params(self, param: str = "now") -> dict[str, Any]:
        """The parameters ``now(param)`` needs: empty on Neo4j, the encoded instant on FalkorDB."""
        return {_param(param): _falkor_now()} if self.native else {}

    def now_shifted(self, seconds_param: str, *, param: str, later: bool) -> str:
        """The current instant moved later or earlier by ``$seconds_param`` seconds.

        On FalkorDB the caller works the instant out once in Python and binds it, already
        encoded, as ``$param``; ``seconds_param`` is then not read by the query.
        """
        if self.native:
            return f"${_param(param)}"
        sign = "+" if later else "-"
        return f"datetime() {sign} duration({{seconds: ${_param(seconds_param)}}})"

    def instant_parameter(self, param: str) -> str:
        """Read a caller-bound UTC ISO timestamp as the engine's stored instant type."""
        placeholder = f"${_param(param)}"
        return placeholder if self.native else f"datetime({placeholder})"

    def instant_value(self, value: object) -> object:
        """A caller's instant (``datetime`` or ISO string) as ``instant_parameter`` expects it bound.

        Neo4j takes the value as given. FalkorDB stores the encoded UTC spelling. ``None`` stays
        ``None`` on both.
        """
        if not self.native or value is None:
            return value
        from menhir.infrastructure.falkor_instant import encode_instant

        if not isinstance(value, (datetime, str)):
            raise TypeError("an instant must be a datetime or an ISO timestamp")
        return encode_instant(value)

    def instant_expression(self, expr: str) -> str:
        """Read an already-bound UTC ISO timestamp expression (e.g. ``row.valid_at``) as the stored instant."""
        return expr if self.native else f"datetime({expr})"

    def range_operand(self, expr: str) -> str:
        """Wrap ``expr`` for a range comparison: FalkorDB range comparisons on an indexed text
        property return wrong rows."""
        return f"toString({expr})" if self.native else expr

    def is_stored_instant_type(self, expr: str) -> str:
        """Test the storage type, not the format of an ISO string on FalkorDB."""
        if self.native:
            return self.is_string_not_null(expr)
        return f"{expr} IS :: ZONED DATETIME NOT NULL"

    def is_string_not_null(self, expr: str) -> str:
        """True when ``expr`` is a non-null string. Both forms are false for NULL."""
        if self.native:
            return f"({expr} IS NOT NULL AND typeOf({expr}) = 'String')"
        return f"({expr} IS :: STRING NOT NULL)"

    def labels(self, param: str, values: list[str]) -> tuple[str, dict[str, Any]]:
        """A label set for ``CREATE (n<labels>)``: the text and the parameters it binds.

        Neo4j takes the list as a parameter. FalkorDB has no dynamic labels, so each value is
        validated by ``literal_identifier`` and written into the text.
        """
        if not values:
            raise ValueError("a node needs at least one label")
        if self.native:
            return ":" + ":".join(literal_identifier(v) for v in values), {}
        return f":$(${_param(param)})", {param: list(values)}

    def to_string_or_null(self, expr: str) -> str:
        """``expr`` as a string, or NULL when it has no string form (a list, NULL, ...)."""
        return f"toString({expr})" if self.native else f"toStringOrNull({expr})"

    def regex_matches(self, expr: str, param: str) -> str:
        """True when ``expr`` matches the regex bound to ``param``.

        Neo4j's ``=~`` matches the whole string; FalkorDB's ``string.matchRegEx`` finds a match
        anywhere. Anchor the pattern with ``^...$`` so both read it the same way.
        """
        placeholder = f"${_param(param)}"
        if self.native:
            return f"size(string.matchRegEx({expr}, {placeholder})) > 0"
        return f"{expr} =~ {placeholder}"

    def vector(self, expr: str) -> str:
        """A list of floats as the engine stores an embedding.

        FalkorDB needs ``vecf32`` for a property its vector functions and indexes read; Neo4j stores
        the list. ``vecf32(NULL)`` is an error, so use ``vector_or_null`` for a nullable value.
        """
        return f"vecf32({expr})" if self.native else expr

    def vector_or_null(self, expr: str) -> str:
        """``vector(expr)``, or NULL when ``expr`` is NULL."""
        if self.native:
            return f"CASE WHEN {expr} IS NULL THEN null ELSE {self.vector(expr)} END"
        return expr

    def cosine_similarity(self, stored: str, query: str) -> str:
        """Cosine similarity on Neo4j's ``(1 + cos) / 2`` scale, rounded to 6 decimals.

        Both engines round to 6 decimals: scores that tie mathematically can differ by about
        1e-8 on FalkorDB, which breaks the tie by score instead of by uuid. A NULL vector gives
        NULL. Neo4j reports the scale directly. FalkorDB's ``vec.cosineDistance`` is
        ``1 - cos``, so convert it; ``stored`` must already be a vector expression on that
        engine, so wrap a plain-list property with ``vector()`` first.
        """
        if self.native:
            right = self.vector(query)
            raw = f"(2 - vec.cosineDistance({stored}, {right})) / 2"
            return f"round(({raw}) * 1000000.0) / 1000000.0"
        raw = f"vector.similarity.cosine({stored}, {query})"
        return f"round(({raw}) * 1000000.0) / 1000000.0"

    def join_text(self, parts: Sequence[str]) -> str:
        """Join text expressions without FalkorDB's 512-byte ``+`` limit.

        Bracket the result next to ``IN``, ``CONTAINS`` or ``ENDS WITH``: FalkorDB, unlike Neo4j,
        binds those tighter than ``+``.

        Neo4j keeps the ``+`` chain. FalkorDB uses ``string.join`` with an empty separator and
        guards a nullable part inside the first argument as a NULL list (``string.join`` returns
        NULL for a NULL list, but raises on a list holding NULL, so nothing relies on ``CASE``). A
        part is provably non-null when it is a quoted string literal or ``coalesce(..., '<lit>')``.
        """
        if not self.native:
            return " + ".join(parts)
        joined_parts = f"[{', '.join(parts)}]"
        guarded = [part for part in parts if not _provably_non_null(part)]
        if not guarded:
            return f"string.join({joined_parts}, '')"
        condition = " OR ".join(f"{part} IS NULL" for part in guarded)
        return f"string.join(CASE WHEN {condition} THEN null ELSE {joined_parts} END, '')"

    def remove_keys(self, variable: str, keys: Sequence[str]) -> str:
        """Remove the named properties from ``variable``.

        FalkorDB takes a static list of validated names. Neo4j has no static multi-key
        ``REMOVE``, so the keys are filtered against ``keys(variable)`` inside ``FOREACH``. With
        no keys both engines get ``SET VAR += {}``, a property-map merge that changes nothing and
        is valid standalone and inside ``FOREACH (x IN .. | <here>)``.
        """
        _plain_identifier(variable)
        if not keys:
            return f"SET {variable} += {{}}"
        if self.native:
            removals = ", ".join(f"{variable}.{literal_identifier(key)}" for key in keys)
            return f"REMOVE {removals}"
        quoted = "[" + ", ".join(f'"{_plain_identifier(key)}"' for key in keys) + "]"
        return f"FOREACH (k IN [k IN keys({variable}) WHERE k IN {quoted}] | REMOVE {variable}[k])"

    def keep_only_keys(
        self, variable: str, keep: Collection[str], *, prefix: str, prefixed: Collection[str]
    ) -> str:
        """Reduce ``variable`` to the ``keep`` keys plus every key starting with ``prefix``.

        FalkorDB rebuilds the node from the sorted union of ``keep`` and ``prefixed``; a missing
        key renders as NULL, which sets nothing. Neo4j removes every other key inside
        ``FOREACH``. With nothing to keep FalkorDB gets ``SET VAR = {}``.
        """
        _plain_identifier(variable)
        _plain_identifier(prefix)
        for key in (*keep, *prefixed):
            _plain_identifier(key)
        kept = sorted(set(keep) | set(prefixed))
        if self.native:
            if not kept:
                return f"SET {variable} = {{}}"
            pairs = ", ".join(
                f"{literal_identifier(k)}: {variable}.{literal_identifier(k)}" for k in kept
            )
            return f"SET {variable} = {{{pairs}}}"
        quoted = "[" + ", ".join(f'"{k}"' for k in sorted(set(keep))) + "]"
        return (
            f"FOREACH (k IN [k IN keys({variable}) WHERE NOT k IN {quoted} "
            f"AND NOT k STARTS WITH '{prefix}'] | REMOVE {variable}[k])"
        )


NEO4J = CypherDialect("neo4j")
FALKOR = CypherDialect("falkor")


def dialect_for(repository: object) -> CypherDialect:
    """The dialect of the repository that will run the query.

    ``FalkorLiteRepository`` declares ``cypher_engine = "falkor"``; this module reads the marker
    instead of importing the class, because ``falkor`` sits in an import cycle with the shared
    repositories that use this module.
    """
    return FALKOR if getattr(type(repository), "cypher_engine", None) == "falkor" else NEO4J
