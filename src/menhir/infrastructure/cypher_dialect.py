"""One place for the Cypher that differs between Neo4j 5 and FalkorDB 4.22 (#1220, #1158).

Write a query once and render each construct below through the dialect of the repository that
runs it (``dialect_for(repo)``). Every renderer here returns an expression or a label list, except
``remove_keys`` and ``keep_only_keys``, which return a write fragment (both are in the erasure
copier registry); a write stays inside the function the registry names.

Each construct is checked on both engines by ``tests/infrastructure/test_cypher_dialect_live.py``
(FalkorDB 4.22.1 via FalkorDBLite 0.11.0; Neo4j 5.26). The upstream FalkorDB reports for each gap
are tracked in #1221.

Constructs with a renderer:

======================  ==============================  ======================================
construct               Neo4j                           FalkorDB 4.22
======================  ==============================  ======================================
element identity        ``elementId(x)``                ``toString(id(x))``
current instant         ``datetime()``                  ``$<param>`` bound to the encoded instant
instant before now      ``datetime() - duration($p)``   ``$p`` bound to the encoded cutoff instant
string type check       ``x IS :: STRING NOT NULL``     ``x IS NOT NULL AND typeOf(x) = 'String'``
dynamic label set       ``:$($param)``                  validated literal labels
string or NULL          ``toStringOrNull(x)``           ``toString(x)`` (NULL in, NULL out)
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

Not differences (checked live, do not adapt): a ``;`` inside a ``//`` comment, and
``NOT x IN list`` precedence and NULL handling, behave the same on both engines.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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


_ISO_DURATION = re.compile(r"P(?:(?P<d>\d+)D)?(?:T(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?(?:(?P<s>\d+)S)?)?")


def _duration_delta(value: str) -> timedelta:
    """An ISO 8601 duration of days, hours, minutes and seconds as a ``timedelta``.

    Years, months and weeks have no fixed length, so they are refused, as is an empty duration.
    """
    match = _ISO_DURATION.fullmatch(value) if isinstance(value, str) else None
    if match is None or not any(match.group(k) for k in "dhms") or value.endswith("T"):
        raise ValueError(f"not a fixed-length ISO 8601 duration: {value!r}")
    return timedelta(
        days=int(match["d"] or 0),
        hours=int(match["h"] or 0),
        minutes=int(match["m"] or 0),
        seconds=int(match["s"] or 0),
    )


def _falkor_before_now(delta: timedelta) -> str:
    """``delta`` before now in FalkorDB's stored spelling (see ``_falkor_now``)."""
    return (datetime.now(UTC) - delta).isoformat()


def _param(name: str) -> str:
    if not _PARAM_NAME.fullmatch(name):
        raise ValueError(f"not a Cypher parameter name: {name!r}")
    return name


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

    def before_now(self, param: str, duration: str) -> tuple[str, dict[str, Any]]:
        """The instant ``duration`` before now: the text and the parameters it binds.

        ``duration`` is an ISO 8601 duration of days to seconds (``"P7D"``). Neo4j binds the string
        under ``param``; FalkorDB has no ``duration()``, so it binds the encoded cutoff instant
        under the same name. Compare it with ``<`` like any stored instant.
        """
        name = _param(param)
        delta = _duration_delta(duration)
        if self.native:
            return f"${name}", {name: _falkor_before_now(delta)}
        return f"datetime() - duration(${name})", {name: duration}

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
