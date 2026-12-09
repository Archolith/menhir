"""One place for the Cypher that differs between Neo4j 5 and FalkorDB 4.22 (#1220, #1158).

Write a query once and render each construct below through the dialect of the repository that
runs it (``dialect_for(repo)``). Every renderer here returns an expression or a label list, never
a write clause, so a write stays inside the function the erasure copier registry names.

Each construct is checked on both engines by ``tests/infrastructure/test_cypher_dialect_live.py``
(FalkorDB 4.22.1 via FalkorDBLite 0.11.0; Neo4j 5.26). The upstream FalkorDB reports for each gap
are tracked in #1221.

Constructs with a renderer:

======================  ==============================  ======================================
construct               Neo4j                           FalkorDB 4.22
======================  ==============================  ======================================
element identity        ``elementId(x)``                ``toString(id(x))``
current instant         ``datetime()``                  ``$<param>`` bound to the encoded instant
string type check       ``x IS :: STRING NOT NULL``     ``x IS NOT NULL AND typeOf(x) = 'String'``
dynamic label set       ``:$($param)``                  validated literal labels
======================  ==============================  ======================================

Differences with no renderer, because the query's shape has to change, not one expression:

* ``EXISTS { MATCH ... }`` and ``COUNT { ... }``: FalkorDB has neither, and a pattern
  comprehension cannot stand in inside ``WHERE`` (it can in a ``WITH``/``RETURN`` projection).
  Project the comprehension first, then filter on the projected value.
* dynamic relationship types (``-[:$(expr)]->``): group the rows by type in Python and emit one
  block per type, with each type passed through ``literal_identifier``.
* dynamic property keys (``REMOVE x[k]``, ``SET x[k] = v``): FalkorDB has no form that picks the
  key at run time. When the keys are known in advance, write a static ``REMOVE x.a, x.b`` (valid on
  both engines). When they are not, read the keys first.
* plain ``DELETE n`` on a node that still has relationships: Neo4j refuses, FalkorDB detaches.
  Do not rely on the refusal as a guard.

Not differences (checked live, do not adapt): a ``;`` inside a ``//`` comment, and
``NOT x IN list`` precedence and NULL handling, behave the same on both engines.
"""

from __future__ import annotations

import re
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


NEO4J = CypherDialect("neo4j")
FALKOR = CypherDialect("falkor")


def dialect_for(repository: object) -> CypherDialect:
    """The dialect of the repository that will run the query.

    ``FalkorLiteRepository`` declares ``cypher_engine = "falkor"``; this module reads the marker
    instead of importing the class, because ``falkor`` sits in an import cycle with the shared
    repositories that use this module.
    """
    return FALKOR if getattr(type(repository), "cypher_engine", None) == "falkor" else NEO4J
