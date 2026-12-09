"""Guards that keep the Neo4j and FalkorDBLite backends from drifting apart (#109, #1158, #1215).

#109 closes on parity with Neo4j plus structure that keeps future work in sync. These two offline
checks are that structure:

1. Operation contract: every public ``GraphBackend`` operation is overridden by BOTH concrete
   backends. The base class refuses a missing operation with ``GraphOperationNotImplemented``, so an
   operation added for one engine only would otherwise ship as a silent runtime refusal on the other.
2. Dialect census: Neo4j-only Cypher constructs may appear only in Neo4j-only modules. Existing uses
   in shared code are listed in ``_SHARED_CODE_BASELINE``; #1220 moves them onto ``cypher_dialect``.
   The census is exact: a new use fails, and a removed use fails until the baseline is lowered to
   match, so the list can only shrink.
"""

from __future__ import annotations

import gc
import io
import re
import tokenize
from collections import Counter
from pathlib import Path

import pytest

from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.falkor_backend import FalkorBackend
from menhir.infrastructure.graph_backend import GraphBackend
from menhir.infrastructure.neo4j_backend import Neo4jBackend

_SRC = Path(__file__).resolve().parents[2] / "src" / "menhir"


# --- 1. Operation contract ---------------------------------------------------------------------


#: Concrete members of the base class that are not engine operations: derived, never overridden.
_NOT_OPERATIONS = frozenset({"dialect"})


def _public_operations() -> list[str]:
    return sorted(
        name
        for name, member in vars(GraphBackend).items()
        if not name.startswith("_")
        and name not in _NOT_OPERATIONS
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


# --- 1b. Dialect follows the backend (#1220) ---------------------------------------------------


def _concrete_backends() -> list[type[GraphBackend]]:
    """Every concrete ``GraphBackend`` subclass in menhir, found the way a new one would appear."""
    found: list[type[GraphBackend]] = []
    pending = list(GraphBackend.__subclasses__())
    while pending:
        klass = pending.pop()
        pending.extend(klass.__subclasses__())
        if klass.__module__.startswith("menhir.") and not getattr(klass, "__abstractmethods__", None):
            found.append(klass)
    return sorted(set(found), key=lambda k: k.__name__)


def _declares_cypher_engine(backend: type) -> bool:
    return any("cypher_engine" in vars(klass) for klass in backend.__mro__)


def _stub_store_for(backend: type[GraphBackend]) -> object:
    """A store whose type carries the backend's ``cypher_engine``, built without a database.

    The real stores need a live server (Neo4j) or falkordblite (Falkor), so the guard uses a stub
    type with the marker, which is all ``dialect_for`` reads.
    """
    engine = getattr(backend, "cypher_engine", None)
    return type(f"{backend.__name__}Store", (), {"cypher_engine": engine})()


def test_backend_census_finds_both_backends() -> None:
    assert {Neo4jBackend, FalkorBackend} <= set(_concrete_backends())


@pytest.mark.parametrize("backend", _concrete_backends(), ids=lambda b: b.__name__)
def test_dialect_follows_graph_backend(backend: type[GraphBackend]) -> None:
    assert _declares_cypher_engine(backend), (
        f"{backend.__name__} has no cypher_engine ClassVar; dialect_for(backend) would silently "
        'return NEO4J. Declare cypher_engine = "neo4j" or "falkor" on the class (#1220).'
    )
    instance = object.__new__(backend)
    instance._store = _stub_store_for(backend)  # noqa: SLF001
    assert dialect_for(instance).engine == instance.name
    assert dialect_for(instance) == dialect_for(instance.store)
    assert instance.dialect == dialect_for(instance)


def test_real_falkor_store_agrees_with_backend() -> None:
    from menhir.infrastructure.falkor import FalkorLiteRepository

    assert dialect_for(object.__new__(FalkorLiteRepository)).engine == FalkorBackend.cypher_engine == "falkor"
    assert dialect_for(object.__new__(FalkorLiteRepository)) == dialect_for(object.__new__(FalkorBackend))


def test_backend_without_cypher_engine_is_detected() -> None:
    class Forgetful(Neo4jBackend.__mro__[1]):  # GraphBackend itself: no marker anywhere
        pass

    try:
        assert not _declares_cypher_engine(Forgetful)
        assert _declares_cypher_engine(Neo4jBackend)
        assert _declares_cypher_engine(FalkorBackend)
    finally:
        del Forgetful
        gc.collect()


# --- 2. Dialect census ---------------------------------------------------------------------------

#: Cypher constructs that FalkorDB 4.22 does not support, each checked live (#1221). The key names
#: the construct in failure messages and the baseline; the pattern finds it in a string literal.
#: `CALL db.indexes()` / `db.constraints()` are deliberately absent: FalkorDB supports both.
#: Not listed because they are NOT differences (checked live): `;` inside a `//` comment and
#: `NOT x IN list` (#1220).
_NEO4J_ONLY_CONSTRUCTS: dict[str, re.Pattern[str]] = {
    "elementId(": re.compile(r"\belementId\("),
    "db.index.vector.": re.compile(r"\bdb\.index\.vector\."),
    "db.awaitIndex(": re.compile(r"\bdb\.awaitIndex\("),
    # FalkorDB has no datetime() in any form. The clock: cypher_dialect now(param) / now_params.
    # A stored or parsed value: pass the encoded instant as a parameter.
    "datetime(": re.compile(r"(?<![\w.])datetime\("),
    # Render through cypher_dialect: is_string_not_null(expr).
    "IS ::": re.compile(r"\bIS\s+(?:NOT\s+)?::"),
    # Render through cypher_dialect: labels(param, values); relationship types per type block.
    ":$(": re.compile(r":\$\("),
    # No renderer: project a pattern comprehension in WITH, then filter (see cypher_dialect).
    "EXISTS {": re.compile(r"\bEXISTS\s*\{", re.IGNORECASE),
    "COUNT {": re.compile(r"\bCOUNT\s*\{", re.IGNORECASE),
}

#: Modules where the constructs above are allowed: Neo4j-only modules, and the dialect module, which
#: renders the Neo4j form only for a Neo4j repository (#1220).
_NEO4J_ONLY_MODULES = (
    "infrastructure/neo4j.py",
    "infrastructure/neo4j_backend/",
    "infrastructure/cypher_dialect.py",
)

#: Uses in shared code. The first three constructs were counted when this guard landed
#: (2026-12-08); the rest were added on 2026-12-09 (#1220) at their count on main then. Lower or
#: remove an entry as each use moves onto cypher_dialect or a native GraphBackend operation. Never
#: raise one. Counts include mentions in docstrings and in string filters (e.g. the falkor_backend
#: modules that drop shared `EXISTS {` clauses): the census reads every string literal.
#: correlation_queries elementId x3: capture_node_state's Neo4j branch (Falkor returns earlier).
#: namespace_rebuild_erase: Neo4j only by design (#1215), refused on FalkorDB before any query.
_SHARED_CODE_BASELINE: dict[tuple[str, str], int] = {
    ("domain/graphiti_coverage_receipt.py", "datetime("): 1,
    ("domain/merge_eligibility.py", "EXISTS {"): 1,
    ("domain/recall_visibility.py", "COUNT {"): 1,
    ("domain/recall_visibility.py", "EXISTS {"): 3,
    ("domain/retention.py", "EXISTS {"): 1,
    ("infrastructure/anchored_time_persist.py", "datetime("): 2,
    ("infrastructure/artifact_repository.py", "EXISTS {"): 2,
    ("infrastructure/artifact_repository.py", "datetime("): 6,
    ("infrastructure/build_report_queries.py", "EXISTS {"): 5,
    ("infrastructure/build_report_queries.py", "datetime("): 5,
    ("infrastructure/candidate_repository.py", "datetime("): 5,
    ("infrastructure/consolidation_queries.py", "EXISTS {"): 2,
    ("infrastructure/consolidation_queries.py", "datetime("): 27,
    ("infrastructure/consolidation_queries.py", "elementId("): 1,
    ("infrastructure/correlation_queries.py", ":$("): 4,
    ("infrastructure/correlation_queries.py", "datetime("): 3,
    ("infrastructure/correlation_queries.py", "elementId("): 3,
    ("infrastructure/count_decision_repository.py", "EXISTS {"): 1,
    ("infrastructure/count_decision_repository.py", "datetime("): 3,
    ("infrastructure/cypher.py", "IS ::"): 1,
    ("infrastructure/cypher.py", "datetime("): 5,
    ("infrastructure/episode_lifecycle.py", "EXISTS {"): 12,
    ("infrastructure/episode_lifecycle.py", "datetime("): 16,
    ("infrastructure/episode_lifecycle.py", "elementId("): 1,
    ("infrastructure/episode_maintenance.py", "EXISTS {"): 2,
    ("infrastructure/episode_maintenance.py", "datetime("): 1,
    ("infrastructure/erasure_fence.py", "EXISTS {"): 2,
    ("infrastructure/erasure_fence.py", "datetime("): 2,
    ("infrastructure/evidence_lifecycle_schema.py", "datetime("): 2,
    ("infrastructure/evidence_lifecycle_schema.py", "elementId("): 9,
    ("infrastructure/evidence_publication_intents_cypher.py", "datetime("): 16,
    ("infrastructure/falkor_backend/_correlation_and_episodes_cypher.py", "EXISTS {"): 2,
    ("infrastructure/falkor_backend/_turn_evidence_cypher.py", "EXISTS {"): 1,
    ("infrastructure/falkor_backend/explorer.py", "COUNT {"): 1,
    ("infrastructure/falkor_backend/publication_and_counting.py", "datetime("): 2,
    ("infrastructure/falkor_backend/queries.py", "EXISTS {"): 2,
    ("infrastructure/falkor_backend/queries.py", "datetime("): 2,
    ("infrastructure/graphiti_edge_invalidation.py", "datetime("): 3,
    ("infrastructure/ingest_receipt_inventory.py", "EXISTS {"): 4,
    ("infrastructure/memory_queries.py", "EXISTS {"): 25,
    ("infrastructure/memory_queries.py", "datetime("): 23,
    ("infrastructure/memory_queries.py", "elementId("): 1,
    ("infrastructure/namespace_rebuild_erase.py", "COUNT {"): 3,
    ("infrastructure/namespace_rebuild_erase.py", "datetime("): 2,
    ("infrastructure/namespace_rebuild_erase.py", "elementId("): 1,
    ("infrastructure/personal_memory_queries.py", "datetime("): 1,
    ("infrastructure/project_identity_binding.py", "datetime("): 7,
    ("infrastructure/projection_lifecycle_repository_reads.py", "IS ::"): 2,
    ("infrastructure/projection_lifecycle_repository_reads.py", "datetime("): 4,
    ("infrastructure/projection_lifecycle_repository_writes.py", "datetime("): 7,
    ("infrastructure/publish_fence.py", "EXISTS {"): 1,
    ("infrastructure/publish_fence.py", "datetime("): 10,
    ("infrastructure/reversion_repository.py", "EXISTS {"): 1,
    ("infrastructure/reversion_repository.py", "datetime("): 2,
    ("infrastructure/schema.py", "datetime("): 2,
    ("infrastructure/schema_ddl.py", "db.awaitIndex("): 1,
    ("infrastructure/structural_anchoring.py", "datetime("): 1,
    ("infrastructure/telemetry/lifecycle_store_stats.py", "datetime("): 8,
    ("infrastructure/telemetry/recall_store_diagnostics.py", "datetime("): 3,
    ("infrastructure/telemetry/recall_store_folds.py", "datetime("): 2,
    ("infrastructure/telemetry/recall_store_receipts.py", "datetime("): 1,
    ("infrastructure/telemetry/tool_usage_query.py", "datetime("): 1,
    ("infrastructure/temporal_repository.py", "datetime("): 1,
    ("infrastructure/todo_repository.py", "datetime("): 8,
    ("infrastructure/tool_event_repository.py", "datetime("): 1,
    ("infrastructure/turn_evidence_repository.py", "EXISTS {"): 10,
    ("infrastructure/turn_evidence_repository.py", "datetime("): 23,
    ("infrastructure/typed_assertion_models.py", "datetime("): 2,
    ("infrastructure/typed_assertion_repair_repository.py", "EXISTS {"): 2,
    ("infrastructure/typed_assertion_write_repository.py", "datetime("): 2,
    ("infrastructure/vector_indexes.py", "db.index.vector."): 5,
    ("infrastructure/verifier_repository.py", "datetime("): 7,
    ("infrastructure/view_projection_repair.py", "datetime("): 12,
    ("infrastructure/view_write_repository.py", "datetime("): 5,
    ("infrastructure/work_artifact_repository.py", "EXISTS {"): 1,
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
            for construct, pattern in _NEO4J_ONLY_CONSTRUCTS.items():
                count = len(pattern.findall(token.string))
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


@pytest.mark.parametrize(
    ("text", "construct"),
    [
        ("RETURN elementId(n)", "elementId("),
        ("SET n.at = datetime()", "datetime("),
        ("SET n.at = datetime($at)", "datetime("),
        ("WHERE x IS :: STRING NOT NULL", "IS ::"),
        ("WHERE x IS NOT :: INTEGER", "IS ::"),
        ("CREATE (n:$($labels))", ":$("),
        ("WHERE EXISTS { MATCH (n)-->() }", "EXISTS {"),
        ("WHERE exists{ (n)-->() }", "EXISTS {"),
        ("RETURN COUNT { (n)-->() } AS c", "COUNT {"),
    ],
)
def test_census_patterns_find_each_construct(text: str, construct: str) -> None:
    assert _NEO4J_ONLY_CONSTRUCTS[construct].search(text)


@pytest.mark.parametrize(
    "text",
    [
        "RETURN localdatetime()",  # a different function
        "RETURN count(n)",  # aggregate, not a subquery
        "WHERE x IS NOT NULL",
        "SET n += $props",
    ],
)
def test_census_patterns_ignore_portable_cypher(text: str) -> None:
    assert not any(pattern.search(text) for pattern in _NEO4J_ONLY_CONSTRUCTS.values())
