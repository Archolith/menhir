"""AST census: every recall-visibility call site declares whether it hides retired memories.

`retire_memory` hides a memory from DEFAULT recall surfaces and leaves it visible (labelled) on
HISTORICAL ones. That split lives in one switch, `include_retired`, on
`default_recall_visibility_cypher` and `search_episode_embeddings`. This census classifies every
call to either in src/menhir, so a new call site has to choose, and `include_retired=True` can
only appear at the allow-listed HISTORICAL sites.

* DEFAULT: no `include_retired`, or a literal False -- retired memories are hidden.
* HISTORICAL: a literal `include_retired=True` -- retired memories stay, labelled.
* MAINTENANCE: a literal `include_retired=True` on a backfill listing, not a recall surface.
* DELEGATE: forwards a variable `include_retired` and decides nothing itself.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

SRC = Path(__file__).parents[1] / "src" / "menhir"

VISIBILITY = "default_recall_visibility_cypher"
SEARCH = "search_episode_embeddings"
TARGETS = (VISIBILITY, SEARCH)

_I = "infrastructure/"
_ELC = _I + "episode_lifecycle_core.py"
_ELP = _I + "episode_lifecycle_processing.py"
_ES = _I + "memory_queries_episode_search.py"
_ESM = "EpisodeEmbeddingSearchMixin."
_FLAG = _I + "memory_queries_flagged.py"
_FLAGM = "FlaggedLookupMixin."
_OV = _I + "memory_queries_overview.py"
_OVM = "MemoryOverviewMixin."
_TL = _I + "memory_queries_timeline.py"
_TLM = "MemoryTimelineMixin."
_SV = _I + "scalar_view_repository.py"
_SVM = "ScalarViewRepositoryMixin."

#: (module, enclosing function, target) -> classification.
CLASSIFIED: dict[tuple[str, str, str], str] = {
    # --- DEFAULT: retired memories are hidden ---------------------------------------------------
    (_ELP, "EpisodeProcessingMixin._fetch_episode_processing_rows", VISIBILITY): "DEFAULT",
    (_I + "candidate_approval_repository.py", "_mention_candidates_cypher", VISIBILITY): "DEFAULT",
    (_FLAG, "_flagged_pin_filter", VISIBILITY): "DEFAULT",
    (_FLAG, "_flagged_twin_exclusion_cypher", VISIBILITY): "DEFAULT",
    (_OV, _OVM + "_fetch_recent_memories_impl", VISIBILITY): "DEFAULT",
    (_FLAG, _FLAGM + "_fetch_flagged_memories_impl", VISIBILITY): "DEFAULT",
    (_FLAG, _FLAGM + "_fetch_flagged_memory_bootstrap_version_impl", VISIBILITY): "DEFAULT",
    (_FLAG, _FLAGM + "_fetch_flagged_pin_counts_impl", VISIBILITY): "DEFAULT",
    (_FLAG, _FLAGM + "fetch_memories_by_scope", VISIBILITY): "DEFAULT",
    (_FLAG, _FLAGM + "fetch_memories_by_type", VISIBILITY): "DEFAULT",
    (
        _I + "memory_queries_provenance.py",
        "MemoryProvenanceMixin._fetch_profile_entity_impl",
        VISIBILITY,
    ): "DEFAULT",
    (
        _I + "memory_queries_provenance.py",
        "MemoryProvenanceMixin._fetch_entity_kinds_impl",
        VISIBILITY,
    ): "DEFAULT",
    (
        _I + "memory_queries_provenance.py",
        "MemoryProvenanceMixin._existing_entity_uuids",
        VISIBILITY,
    ): "DEFAULT",
    (
        _I + "memory_queries_provenance.py",
        "MemoryProvenanceMixin._list_profile_entities_impl",
        VISIBILITY,
    ): "DEFAULT",
    (
        _I + "memory_queries_provenance.py",
        "MemoryProvenanceMixin._find_entities_by_relation_said_impl",
        VISIBILITY,
    ): "DEFAULT",
    # Views never carry memory_retired, so these are unchanged by the marker.
    (_SV, _SVM + "_fetch_current", VISIBILITY): "DEFAULT",
    (_SV, _SVM + "_view_visibility", VISIBILITY): "DEFAULT",
    (_I + "view_query_repository.py", "ViewQueryRepositoryMixin.list_views", VISIBILITY): "DEFAULT",
    # The source-memory lane of ranked recall, and its same-session neighbor window (#1057).
    ("services/recall_pipeline_sources.py", "_build_source_memories", SEARCH): "DEFAULT",
    (_ES, _ESM + "_get_session_episode_neighbors_neo4j", VISIBILITY): "DEFAULT",
    # --- DELEGATE: threads the caller's choice through ------------------------------------------
    (_ES, _ESM + "_append_resolved_episode_filter", VISIBILITY): "DELEGATE",
    (_ES, _ESM + "_finalize_native_episode_lookup", VISIBILITY): "DELEGATE",
    (_ES, _ESM + "_search_episode_embeddings_impl", VISIBILITY): "DELEGATE",
    (_I + "memory_graph_adapter_memory_queries.py", "MemoryQueryMixin.search_episode_embeddings", SEARCH): "DELEGATE",
    (_ES, _ESM + "search_episode_embeddings", SEARCH): "DELEGATE",
    # --- MAINTENANCE: embedding backfill must cover retired episodes so history can find them ----
    # The listing and the ingest-export coverage read share this population predicate.
    (_ELC, "source_embedding_population_cypher", VISIBILITY): "MAINTENANCE",
    (_I + "falkor_backend/_correlation_and_episodes_cypher.py", "source_embedding_match_falkor", VISIBILITY): "MAINTENANCE",
    # --- HISTORICAL: retired memories stay, labelled `retired` ----------------------------------
    (_TL, _TLM + "_timeline_episode_where", VISIBILITY): "HISTORICAL",
    (_I + "neo4j_backend/pending_reads.py", "PendingReadMixin.resolve_timeline_subject", VISIBILITY): "HISTORICAL",
    ("services/recall_pipeline_history.py", "run_recall_history", SEARCH): "HISTORICAL",
    ("services/timeline_service.py", "run_recall_timeline", SEARCH): "HISTORICAL",
}


#: Classification -> what the source shows: both HISTORICAL and MAINTENANCE pass a literal True.
_SOURCE_KIND = {"HISTORICAL": "TRUE", "MAINTENANCE": "TRUE"}


def _name_of(node: ast.AST) -> str | None:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _functions(tree: ast.AST):
    def walk(node, prefix):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}.{child.name}" if prefix else child.name
                if not isinstance(child, ast.ClassDef):
                    yield name, child
                yield from walk(child, name)
            else:
                yield from walk(child, prefix)
    yield from walk(tree, "")


def _own_nodes(func: ast.AST):
    stack = list(ast.iter_child_nodes(func))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            stack.extend(ast.iter_child_nodes(node))


def _kind(call: ast.Call) -> str:
    for kw in call.keywords:
        if kw.arg == "include_retired":
            if isinstance(kw.value, ast.Constant):
                return "TRUE" if kw.value.value is True else "DEFAULT"
            return "DELEGATE"
    return "DEFAULT"


def find_sites(source: str, rel: str) -> dict[tuple[str, str, str], set[str]]:
    """(module, function, target) -> kinds seen. A target may be called or handed to to_thread."""
    out: dict[tuple[str, str, str], set[str]] = {}
    for qualname, func in _functions(ast.parse(source)):
        for node in _own_nodes(func):
            if not isinstance(node, ast.Call):
                continue
            names = {_name_of(node.func), *(_name_of(a) for a in node.args)}
            for target in TARGETS:
                if target in names:
                    out.setdefault((rel, qualname, target), set()).add(_kind(node))
    return out


def _all_sites() -> dict[tuple[str, str, str], set[str]]:
    sites: dict[tuple[str, str, str], set[str]] = {}
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        for key, kinds in find_sites(path.read_text(encoding="utf-8"), rel).items():
            sites.setdefault(key, set()).update(kinds)
    return sites


def test_every_visibility_call_site_is_classified() -> None:
    sites = _all_sites()
    unclassified = sorted(set(sites) - set(CLASSIFIED))
    assert not unclassified, (
        "classify each new call as DEFAULT (hides retired) or HISTORICAL (include_retired=True): "
        f"{unclassified}"
    )
    stale = sorted(set(CLASSIFIED) - set(sites))
    assert not stale, f"classified call sites that no longer exist: {stale}"


def test_each_call_site_matches_its_classification() -> None:
    mismatched = [
        f"{key}: classified {CLASSIFIED[key]}, source is {sorted(kinds)}"
        for key, kinds in sorted(_all_sites().items())
        if key in CLASSIFIED and kinds != {_SOURCE_KIND.get(CLASSIFIED[key], CLASSIFIED[key])}
    ]
    assert not mismatched, mismatched


def test_include_retired_true_only_at_historical_sites() -> None:
    allowed = {key for key, kind in CLASSIFIED.items() if kind in ("HISTORICAL", "MAINTENANCE")}
    offenders = sorted(
        key for key, kinds in _all_sites().items() if "TRUE" in kinds and key not in allowed
    )
    assert not offenders, f"include_retired=True outside the HISTORICAL allow-list: {offenders}"


def test_default_surfaces_never_opt_in() -> None:
    # The recall pipeline's source lane is the one DEFAULT caller of the search; it must not
    # pass include_retired at all.
    sites = _all_sites()
    assert sites[("services/recall_pipeline_sources.py", "_build_source_memories", SEARCH)] == {"DEFAULT"}
