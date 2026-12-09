"""Guards that keep the Neo4j and FalkorDBLite backends from drifting apart (#109, #1158, #1215).

#109 closes on parity with Neo4j plus structure that keeps future work in sync. These two offline
checks are that structure:

1. Operation contract: every public ``GraphBackend`` operation is overridden by BOTH concrete
   backends. The base class refuses a missing operation with ``GraphOperationNotImplemented``, so an
   operation added for one engine only would otherwise ship as a silent runtime refusal on the other.
2. Dialect census: Neo4j-only Cypher constructs may appear only in Neo4j-only modules. Existing uses
   in shared code are listed in ``_SHARED_CODE_BASELINE``; #1215 is removing them. The census is
   exact: a new use fails, and a removed use fails until the baseline is lowered to match, so the
   list can only shrink.
"""

from __future__ import annotations

import io
import tokenize
from collections import Counter
from pathlib import Path

import pytest

from menhir.infrastructure.falkor_backend import FalkorBackend
from menhir.infrastructure.graph_backend import GraphBackend
from menhir.infrastructure.neo4j_backend import Neo4jBackend

_SRC = Path(__file__).resolve().parents[2] / "src" / "menhir"


# --- 1. Operation contract ---------------------------------------------------------------------


def _public_operations() -> list[str]:
    return sorted(
        name
        for name, member in vars(GraphBackend).items()
        if not name.startswith("_")
        and (callable(member) or isinstance(member, property))
    )


def _overrides(backend: type[GraphBackend], name: str) -> bool:
    for klass in backend.__mro__:
        if klass is GraphBackend:
            return False
        if name in vars(klass):
            return True
    return False


def test_graph_backend_declares_operations() -> None:
    # Sanity: the contract below is vacuous if the operation list comes back empty.
    assert len(_public_operations()) > 100


@pytest.mark.parametrize(
    "backend", [Neo4jBackend, FalkorBackend], ids=lambda b: b.__name__
)
def test_every_graph_backend_operation_is_implemented_by_both_backends(
    backend: type[GraphBackend],
) -> None:
    missing = [name for name in _public_operations() if not _overrides(backend, name)]
    assert not missing, (
        f"{backend.__name__} does not implement {len(missing)} GraphBackend operation(s): {missing}. "
        "Implement each one natively for this engine (see #109's definition of done); "
        "an operation that exists for one engine only is a silent refusal on the other."
    )


# --- 2. Dialect census ---------------------------------------------------------------------------

#: Cypher constructs that FalkorDB does not support. `CALL db.indexes()` / `db.constraints()` are
#: deliberately absent: FalkorDB supports both.
_NEO4J_ONLY_CONSTRUCTS = ("elementId(", "db.index.vector.", "db.awaitIndex(")

#: Modules where the constructs above are allowed: Neo4j-only modules, and the dialect module, which
#: renders the Neo4j form only for a Neo4j repository (#1220).
_NEO4J_ONLY_MODULES = (
    "infrastructure/neo4j.py",
    "infrastructure/neo4j_backend/",
    "infrastructure/cypher_dialect.py",
)

#: Uses in shared code on main at the time this guard landed (2026-12-08). #1215 decides, per use,
#: whether Falkor can reach it; lower or remove an entry as each use is fixed. Never raise one.
_SHARED_CODE_BASELINE: dict[tuple[str, str], int] = {
    ("infrastructure/consolidation_queries.py", "elementId("): 1,
    # 3 left: capture_node_state's Neo4j branch (Falkor returns earlier). merge_entity: #1215.
    ("infrastructure/correlation_queries.py", "elementId("): 3,
    ("infrastructure/episode_lifecycle.py", "elementId("): 1,
    ("infrastructure/evidence_lifecycle_schema.py", "elementId("): 9,
    ("infrastructure/memory_queries.py", "elementId("): 5,
    ("infrastructure/namespace_rebuild_erase.py", "elementId("): 1,
    ("infrastructure/schema_ddl.py", "db.awaitIndex("): 1,
    ("infrastructure/vector_indexes.py", "db.index.vector."): 5,
    ("infrastructure/work_artifact_repository.py", "elementId("): 4,
}

_STRING_TOKENS = {tokenize.STRING} | (
    {tokenize.FSTRING_MIDDLE} if hasattr(tokenize, "FSTRING_MIDDLE") else set()
)


def _shared_code_uses() -> Counter[tuple[str, str]]:
    """Count Neo4j-only constructs inside string literals (where Cypher lives) in shared modules."""

    uses: Counter[tuple[str, str]] = Counter()
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC).as_posix()
        if rel.startswith(_NEO4J_ONLY_MODULES):
            continue
        source = path.read_text(encoding="utf-8")
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type not in _STRING_TOKENS:
                continue
            for construct in _NEO4J_ONLY_CONSTRUCTS:
                count = token.string.count(construct)
                if count:
                    uses[(rel, construct)] += count
    return uses


def test_no_new_neo4j_only_cypher_in_shared_code() -> None:
    found = _shared_code_uses()
    grown = {
        key: (count, _SHARED_CODE_BASELINE.get(key, 0))
        for key, count in found.items()
        if count > _SHARED_CODE_BASELINE.get(key, 0)
    }
    assert not grown, (
        "Neo4j-only Cypher added to shared code (file, construct) -> (found, allowed): "
        f"{grown}. FalkorDB cannot run it. Render the construct through "
        "menhir.infrastructure.cypher_dialect (dialect_for(repo).element_id(...) and friends), route "
        "the query through a GraphBackend operation with a native implementation per engine, or use "
        "a portable identity such as the stored uuid (#1220). Do not raise the baseline."
    )


def test_neo4j_only_cypher_baseline_is_current() -> None:
    found = _shared_code_uses()
    stale = {
        key: (found.get(key, 0), allowed)
        for key, allowed in _SHARED_CODE_BASELINE.items()
        if found.get(key, 0) < allowed
    }
    assert not stale, (
        "Neo4j-only Cypher was removed from shared code; lower _SHARED_CODE_BASELINE to match so it "
        f"cannot creep back. (file, construct) -> (found, baseline): {stale}"
    )
