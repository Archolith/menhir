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

import ast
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
#: correlation_queries_eligibility elementId x3: capture_node_state's Neo4j branch (Falkor returns earlier).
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
    ("infrastructure/consolidation_queries_conflict_status.py", "datetime("): 12,
    ("infrastructure/consolidation_queries_core.py", "EXISTS {"): 2,
    ("infrastructure/consolidation_queries_core.py", "datetime("): 1,
    ("infrastructure/consolidation_queries_decay.py", "datetime("): 6,
    ("infrastructure/consolidation_queries_decay.py", "elementId("): 1,
    ("infrastructure/consolidation_queries_maintenance.py", "datetime("): 2,
    ("infrastructure/consolidation_queries_session.py", "datetime("): 6,
    ("infrastructure/correlation_queries_core.py", ":$("): 2,
    ("infrastructure/correlation_queries_edges.py", "datetime("): 3,
    ("infrastructure/correlation_queries_eligibility.py", "elementId("): 3,
    ("infrastructure/correlation_queries_snapshots.py", ":$("): 2,
    ("infrastructure/count_decision_repository.py", "EXISTS {"): 1,
    ("infrastructure/count_decision_repository.py", "datetime("): 3,
    ("infrastructure/cypher.py", "IS ::"): 1,
    ("infrastructure/cypher.py", "datetime("): 5,
    ("infrastructure/episode_lifecycle_claim.py", "EXISTS {"): 4,
    ("infrastructure/episode_lifecycle_core.py", "EXISTS {"): 2,
    ("infrastructure/episode_lifecycle_core.py", "datetime("): 11,
    ("infrastructure/episode_lifecycle_embedding.py", "EXISTS {"): 3,
    ("infrastructure/episode_lifecycle_embedding.py", "datetime("): 1,
    ("infrastructure/episode_lifecycle_embedding.py", "elementId("): 1,
    ("infrastructure/episode_lifecycle_pending.py", "datetime("): 1,
    ("infrastructure/episode_lifecycle_processing.py", "datetime("): 1,
    ("infrastructure/episode_lifecycle_twins.py", "EXISTS {"): 3,
    ("infrastructure/episode_lifecycle_twins.py", "datetime("): 2,
    ("infrastructure/episode_maintenance.py", "EXISTS {"): 2,
    ("infrastructure/episode_maintenance.py", "datetime("): 1,
    ("infrastructure/erasure_fence.py", "EXISTS {"): 2,
    ("infrastructure/erasure_fence.py", "datetime("): 2,
    ("infrastructure/evidence_lifecycle_schema.py", "datetime("): 2,
    ("infrastructure/evidence_lifecycle_schema.py", "elementId("): 9,
    ("infrastructure/evidence_publication_intents_cypher.py", "datetime("): 16,
    ("infrastructure/falkor_backend/_correlation_and_episodes_cypher.py", "EXISTS {"): 2,
    ("infrastructure/falkor_backend/_turn_evidence_cypher_receipts.py", "EXISTS {"): 1,
    ("infrastructure/falkor_backend/explorer.py", "COUNT {"): 1,
    ("infrastructure/falkor_backend/publication_and_counting.py", "datetime("): 2,
    ("infrastructure/falkor_backend/queries.py", "EXISTS {"): 2,
    ("infrastructure/falkor_backend/queries.py", "datetime("): 2,
    ("infrastructure/graphiti_edge_invalidation.py", "datetime("): 3,
    ("infrastructure/ingest_receipt_inventory.py", "EXISTS {"): 4,
    ("infrastructure/memory_queries_core.py", "EXISTS {"): 3,
    ("infrastructure/memory_queries_derived.py", "EXISTS {"): 3,
    ("infrastructure/memory_queries_derived.py", "elementId("): 1,
    ("infrastructure/memory_queries_episode_search.py", "EXISTS {"): 2,
    ("infrastructure/memory_queries_erasure.py", "EXISTS {"): 10,
    ("infrastructure/memory_queries_flagged.py", "EXISTS {"): 1,
    ("infrastructure/memory_queries_namespace_erase.py", "EXISTS {"): 4,
    ("infrastructure/memory_queries_overview.py", "datetime("): 2,
    ("infrastructure/memory_queries_rederive.py", "datetime("): 1,
    ("infrastructure/memory_queries_timeline.py", "EXISTS {"): 2,
    ("infrastructure/memory_queries_timeline.py", "datetime("): 19,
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
    ("infrastructure/todo_repository_core.py", "datetime("): 2,
    ("infrastructure/todo_repository_create.py", "datetime("): 2,
    ("infrastructure/todo_repository_lifecycle.py", "datetime("): 2,
    ("infrastructure/todo_repository_read.py", "datetime("): 1,
    ("infrastructure/todo_repository_search.py", "datetime("): 1,
    ("infrastructure/turn_evidence_repository_claims.py", "datetime("): 5,
    ("infrastructure/turn_evidence_repository_core.py", "datetime("): 4,
    ("infrastructure/turn_evidence_repository_occurrences.py", "EXISTS {"): 2,
    ("infrastructure/turn_evidence_repository_occurrences.py", "datetime("): 5,
    ("infrastructure/turn_evidence_repository_purge.py", "EXISTS {"): 8,
    ("infrastructure/turn_evidence_repository_purge.py", "datetime("): 6,
    ("infrastructure/turn_evidence_repository_record.py", "datetime("): 3,
    ("infrastructure/typed_assertion_models.py", "datetime("): 2,
    ("infrastructure/typed_assertion_repair_repository.py", "EXISTS {"): 2,
    ("infrastructure/typed_assertion_write_repository.py", "datetime("): 2,
    ("infrastructure/vector_indexes.py", "db.index.vector."): 5,
    ("infrastructure/verifier_repository.py", "datetime("): 7,
    ("infrastructure/view_projection_repair.py", "datetime("): 12,
    ("infrastructure/view_write_repository.py", "datetime("): 2,
    ("infrastructure/view_write_repository_fact_provenance.py", "datetime("): 1,
    ("infrastructure/view_write_repository_write.py", "datetime("): 2,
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


# --- Engine-switch ratchet (#1220) ------------------------------------------------------------
# Shared code should pick its engine through dialect_for(repo) / GraphBackend.dialect, not by an
# ad-hoc switch. The census below counts today's switches per module from the AST (comments,
# docstrings and string literals never count). Same contract as _SHARED_CODE_BASELINE: a new module
# or construct, or a count above baseline, fails; a count below baseline fails until the baseline is
# lowered, so it can only shrink. Never raise an entry.

#: Modules that own the engine split: switches there are the implementation, not a leak.
_ENGINE_SWITCH_EXEMPT_MODULES = (
    "infrastructure/neo4j.py",
    "infrastructure/falkor.py",
    "infrastructure/neo4j_backend/",
    "infrastructure/falkor_backend/",
    "infrastructure/cypher_dialect.py",
    "infrastructure/graph_backend.py",
)

#: Private engine-probe helpers found in src (each is its own construct, named after the helper). Some
#: are functions, some are properties; every reference counts (a call, a bare Name, `obj.helper`),
#: except the helper's own `def`.
_PROBE_HELPERS = frozenset({"_is_falkor", "_is_falkor_driver", "_is_falkor_tx", "_is_falkor_write_plan"})


def _terminal_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _names_falkor_repository(node: ast.expr) -> bool:
    if isinstance(node, ast.Tuple):
        return any(_names_falkor_repository(element) for element in node.elts)
    return _terminal_name(node) == "FalkorLiteRepository"


def _engine_switches_in_source(source: str) -> Counter[str]:
    """Count ad-hoc engine switches in one module's source, by construct."""

    found: Counter[str] = Counter()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            if (
                _terminal_name(node.func) == "isinstance"
                and len(node.args) == 2
                and _names_falkor_repository(node.args[1])
            ):
                found["isinstance-falkor"] += 1
        elif isinstance(node, ast.Name):
            # A Call's func is itself the Name/Attribute, so references alone cover calls.
            if isinstance(node.ctx, ast.Load) and node.id in _PROBE_HELPERS:
                found[node.id] += 1
        elif isinstance(node, ast.Attribute):
            if node.attr in _PROBE_HELPERS:
                found[node.attr] += 1
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
                if arg.arg == "native":
                    found["native: bool"] += 1
            for arg in (args.vararg, args.kwarg):
                if arg is not None and arg.arg == "native":
                    found["native: bool"] += 1
    return found


def _engine_switches_for(rel: str, source: str) -> Counter[tuple[str, str]]:
    if rel.startswith(_ENGINE_SWITCH_EXEMPT_MODULES):
        return Counter()
    return Counter({(rel, construct): n for construct, n in _engine_switches_in_source(source).items()})


def _engine_switch_uses() -> Counter[tuple[str, str]]:
    uses: Counter[tuple[str, str]] = Counter()
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC).as_posix()
        uses.update(_engine_switches_for(rel, path.read_text(encoding="utf-8")))
    return uses


def _engine_switch_growth(
    found: Counter[tuple[str, str]], baseline: dict[tuple[str, str], int]
) -> dict[tuple[str, str], tuple[int, int]]:
    return {key: (n, baseline.get(key, 0)) for key, n in found.items() if n > baseline.get(key, 0)}


def _engine_switch_shrink(
    found: Counter[tuple[str, str]], baseline: dict[tuple[str, str], int]
) -> dict[tuple[str, str], tuple[int, int]]:
    return {key: (found.get(key, 0), n) for key, n in baseline.items() if found.get(key, 0) < n}


_ENGINE_SWITCH_BASELINE: dict[tuple[str, str], int] = {
    ("domain/merge_eligibility.py", "native: bool"): 1,
    ("domain/recall_visibility.py", "native: bool"): 3,
    ("domain/retention.py", "native: bool"): 2,
    ("infrastructure/correlation_queries.py", "isinstance-falkor"): 1,
    ("infrastructure/correlation_queries_edges.py", "isinstance-falkor"): 1,
    ("infrastructure/correlation_queries_eligibility.py", "isinstance-falkor"): 1,
    ("infrastructure/cypher.py", "native: bool"): 2,
    ("infrastructure/episode_lifecycle_claim.py", "isinstance-falkor"): 3,
    ("infrastructure/episode_lifecycle_core.py", "isinstance-falkor"): 6,
    ("infrastructure/episode_lifecycle_embedding.py", "isinstance-falkor"): 3,
    ("infrastructure/episode_lifecycle_evidence.py", "isinstance-falkor"): 2,
    ("infrastructure/episode_lifecycle_pending.py", "isinstance-falkor"): 2,
    ("infrastructure/episode_lifecycle_processing.py", "isinstance-falkor"): 2,
    ("infrastructure/episode_lifecycle_ready.py", "isinstance-falkor"): 1,
    ("infrastructure/episode_lifecycle_twins.py", "isinstance-falkor"): 4,
    ("infrastructure/erasure_fence.py", "_is_falkor"): 4,
    ("infrastructure/erasure_fence.py", "isinstance-falkor"): 1,
    ("infrastructure/erasure_fence.py", "native: bool"): 4,
    ("infrastructure/evidence_lifecycle_schema.py", "isinstance-falkor"): 2,
    ("infrastructure/graphiti_edge_invalidation.py", "_is_falkor_driver"): 1,
    ("infrastructure/graphiti_edge_invalidation.py", "native: bool"): 2,
    ("infrastructure/memory_queries_candidate.py", "native: bool"): 2,
    ("infrastructure/memory_queries_episode_search.py", "native: bool"): 3,
    ("infrastructure/memory_queries_flagged.py", "native: bool"): 3,
    ("infrastructure/memory_queries_overview.py", "native: bool"): 1,
    ("infrastructure/memory_queries_provenance.py", "native: bool"): 3,
    ("infrastructure/memory_queries_rederive.py", "native: bool"): 1,
    ("infrastructure/memory_queries_retention.py", "native: bool"): 1,
    ("infrastructure/namespace_rebuild_erase.py", "isinstance-falkor"): 1,
    ("infrastructure/publish_fence.py", "_is_falkor_tx"): 2,
    ("infrastructure/publish_fence.py", "isinstance-falkor"): 7,
    ("infrastructure/publish_fence.py", "native: bool"): 1,
    ("infrastructure/typed_assertion_models.py", "native: bool"): 1,
    ("infrastructure/typed_assertion_reconciliation.py", "isinstance-falkor"): 2,
    ("infrastructure/typed_assertion_write_repository.py", "isinstance-falkor"): 5,
    ("infrastructure/vector_indexes.py", "isinstance-falkor"): 2,
    ("infrastructure/view_write_repository.py", "_is_falkor"): 2,
    ("infrastructure/view_write_repository.py", "_is_falkor_write_plan"): 1,
    ("infrastructure/view_write_repository_write.py", "_is_falkor_write_plan"): 3,
    ("infrastructure/view_write_repository.py", "isinstance-falkor"): 2,
}


def test_no_new_engine_switches_in_shared_code() -> None:
    grown = _engine_switch_growth(_engine_switch_uses(), _ENGINE_SWITCH_BASELINE)
    assert not grown, (
        "Ad-hoc engine switch added to shared code (file, construct) -> (found, allowed): "
        f"{grown}. Pick the engine through dialect_for(repo) / GraphBackend.dialect (and its "
        ".native / renderers in menhir.infrastructure.cypher_dialect), or route the work through a "
        "GraphBackend operation with a native implementation per engine (#1220). Do not raise the "
        "baseline."
    )


def test_engine_switch_baseline_is_current() -> None:
    stale = _engine_switch_shrink(_engine_switch_uses(), _ENGINE_SWITCH_BASELINE)
    assert not stale, (
        "Engine switches were removed from shared code; lower _ENGINE_SWITCH_BASELINE to match so "
        f"they cannot creep back. (file, construct) -> (found, baseline): {stale}"
    )


@pytest.mark.parametrize(
    ("source", "construct", "count"),
    [
        ("isinstance(x, FalkorLiteRepository)", "isinstance-falkor", 1),
        ("isinstance(x, mod.FalkorLiteRepository)", "isinstance-falkor", 1),
        ("isinstance(x, (Foo, FalkorLiteRepository))", "isinstance-falkor", 1),
        ("isinstance(x, (Foo, mod.FalkorLiteRepository))", "isinstance-falkor", 1),
        ("a = isinstance(x, FalkorLiteRepository) or isinstance(y, FalkorLiteRepository)", "isinstance-falkor", 2),
        ("_is_falkor(x)", "_is_falkor", 1),
        ("self._is_falkor(x)", "_is_falkor", 1),
        ("_is_falkor_driver(x)", "_is_falkor_driver", 1),
        ("_is_falkor_tx(x)", "_is_falkor_tx", 1),
        ("self._is_falkor_write_plan()", "_is_falkor_write_plan", 1),
        ("if self._is_falkor:\n    pass", "_is_falkor", 1),
        ("x = a and self._is_falkor_write_plan", "_is_falkor_write_plan", 1),
        ("class C:\n    def _is_falkor(self): return self._is_falkor_write_plan", "_is_falkor_write_plan", 1),
        ("def f(native): ...", "native: bool", 1),
        ("def f(a, *, native: bool): ...", "native: bool", 1),
        ("def f(native: bool = False): ...", "native: bool", 1),
        ("async def f(self, a, native=True, *, b): ...", "native: bool", 1),
        ("def f(native, /, b): ...", "native: bool", 1),
        ("g = lambda native: native", "native: bool", 1),
    ],
)
def test_engine_switch_census_finds_each_construct(source: str, construct: str, count: int) -> None:
    assert _engine_switches_in_source(source)[construct] == count


@pytest.mark.parametrize(
    "source",
    [
        "# isinstance(x, FalkorLiteRepository)\n# _is_falkor(x)\n# def f(native): ...",
        'def f():\n    """isinstance(x, FalkorLiteRepository); _is_falkor(x); native=True"""\n',
        's = "isinstance(x, FalkorLiteRepository) and _is_falkor(x)"',
        "isinstance(x, Neo4jRepository)",
        "isinstance(x, (int, str))",
        "isinstance(x, FalkorLiteRepositoryFactory)",
        "def_is_falkor = 1",
        "f(native=True)",  # a call argument is not a parameter
        "def f(not_native, nativex): ...",
        "def _is_falkor(x): ...",  # a definition is not a reference
        "class C:\n    @property\n    def _is_falkor(self): return 1",
        'getattr(x, "_is_falkor")',  # a string is not a reference
    ],
)
def test_engine_switch_census_ignores_non_switches(source: str) -> None:
    assert not _engine_switches_in_source(source)


def test_engine_switch_census_skips_exempt_modules() -> None:
    source = "def f(native): return isinstance(x, FalkorLiteRepository)"
    for rel in (
        "infrastructure/neo4j.py",
        "infrastructure/falkor.py",
        "infrastructure/neo4j_backend/queries.py",
        "infrastructure/falkor_backend/__init__.py",
        "infrastructure/cypher_dialect.py",
        "infrastructure/graph_backend.py",
    ):
        assert not _engine_switches_for(rel, source), rel
    assert _engine_switches_for("services/anything.py", source) == Counter(
        {("services/anything.py", "isinstance-falkor"): 1, ("services/anything.py", "native: bool"): 1}
    )


def test_engine_switch_ratchet_fails_on_growth_and_on_shrink() -> None:
    key = ("services/anything.py", "isinstance-falkor")
    assert _engine_switch_growth(Counter({key: 3}), {key: 2}) == {key: (3, 2)}
    assert _engine_switch_growth(Counter({key: 1}), {}) == {key: (1, 0)}
    assert not _engine_switch_growth(Counter({key: 2}), {key: 2})
    assert _engine_switch_shrink(Counter({key: 1}), {key: 2}) == {key: (1, 2)}
    assert _engine_switch_shrink(Counter(), {key: 2}) == {key: (0, 2)}
    assert not _engine_switch_shrink(Counter({key: 2}), {key: 2})
