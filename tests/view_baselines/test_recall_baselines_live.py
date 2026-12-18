"""Recall and ingested-graph baselines (#727 A0, #576 M0).

Recall is frozen against a FIXED graph (`tests/fixtures/view_baselines/recall_graph.json`), not a fresh
ingest: output differs across fresh ingests. The test loads that fixture and never ingests, unless
`MENHIR_REBUILD_RECALL_GRAPH=1`: then it ingests a small fixed corpus through the real ingest path under
the in-process loopback `_TokenProviderHandler` (no model, no network beyond 127.0.0.1), plants
the typed scalar and counted corpus, rewrites the fixture from the export, and fails by design. The
graph is rebuilt only on purpose, because every rebuild changes every uuid and so the whole golden.
`MENHIR_UPDATE_VIEW_BASELINES=1` rewrites only the ordered recall and build_context golden
`recall_results.json` from the committed graph (and fails by design).
The golden does not cover ingest determinism. Wall-clock reads on the recall path are pinned
(`frozen_clock`).

Cross-encoder rerank is pinned OFF and auto-download OFF. A rerank-on variant is frozen only when a
model directory is configured in MENHIR_A0_RERANK_MODEL_DIR (skipped otherwise; nothing is fetched).

Determinism gate: the query list runs twice in one process and must be identical BEFORE the golden is
compared. Nothing is sorted to hide a tie.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import datetime as datetime_module
import gzip
import hashlib
import json
import os
import re
import sys
import threading
from collections.abc import Iterator
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from typing import Any

import pytest

from menhir.config import MemorySettings
from menhir.core.backend_shared import _to_jsonable
from menhir.domain.recall import QueryPreset
from menhir.domain.session import new_session
from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository
from menhir.infrastructure.view_embedder import make_view_embedder, view_embedder_version
from tests.e2e._harness.providers import (
    DeterministicProviderHandler,
    local_provider_environment,
)
from tests.view_baselines import corpus
from tests.view_baselines.golden import GOLDEN_DIR, UPDATE_ENV, assert_matches_golden, dump
from tests.view_baselines.graph_fixture import export_graph, load_graph, read_graph, write_graph
from tests.view_baselines.normalize import _UUID_RE, normalize
from tests.view_baselines.test_stored_view_baselines_live import populate

pytestmark = [pytest.mark.online]

NS_ONE = corpus.NS_A          # typed corpus planted here too (scalar + counted slots)
NS_TWO = "a0-recall-b"

TURNS: tuple[tuple[str, str], ...] = (
    (NS_ONE, "The Atlas Lantern service uses Stripe for card payments."),
    (NS_ONE, "The Atlas Lantern refund approval threshold is 1275 dollars."),
    (NS_ONE, "Correction: the Atlas Lantern refund approval threshold is 3840 dollars now."),
    (NS_ONE, "The Atlas Lantern on-call rotation changes every Monday morning."),
    (NS_ONE, "Quarterly review notes were filed under the finance folder."),
    (NS_TWO, "The Atlas Lantern service in the second tenant uses Stripe."),
    (NS_TWO, "The Atlas Lantern refund approval threshold is 1275 dollars."),
    (NS_TWO, "The bakery order for the offsite is forty croissants."),
)

QUERIES: tuple[tuple[str, str], ...] = (
    (NS_ONE, "What is the Atlas Lantern refund approval threshold?"),
    (NS_ONE, "What was the refund threshold before the correction?"),
    (NS_ONE, "Which payment provider does the Atlas Lantern service use?"),
    (NS_ONE, "How many museum visits have I made?"),
    (NS_ONE, "How many do I own?"),
    (NS_ONE, "As of January 2026, how many did I own?"),
    (NS_ONE, "When does the on-call rotation change?"),
    (NS_ONE, "How many croissants are in the bakery order?"),   # cross-namespace probe: NS_TWO only
    (NS_TWO, "What is the Atlas Lantern refund approval threshold?"),
    (NS_TWO, "How many museum visits have I made?"),              # cross-namespace probe: NS_ONE only
)

KEEP = [corpus.subject_uuid(NS_ONE, s) for s in ("me", "cat")]
TS_KEYS = (
    "created_at", "updated_at", "expired_at", "last_accessed", "last_touched", "recorded_at",
    "ingested_at", "queued_at", "reference_time", "retrieved_at", "elapsed_ms", "latency_ms", "timing_ms",
)


class _TokenProviderHandler(DeterministicProviderHandler):
    """Embeds by shared tokens: unrelated texts fall below the recall similarity floors (#1185).

    It serves ingest as well as recall, so it also shapes the fixed graph's entity resolution."""

    EMBEDDING_ANCHOR = 0.05


@pytest.fixture
def provider() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TokenProviderHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def _settings(base_url: str, monkeypatch: pytest.MonkeyPatch, **over: Any) -> MemorySettings:
    for key, value in local_provider_environment(base_url).items():
        monkeypatch.setenv(key, value)
    return dataclasses.replace(
        MemorySettings.from_env(), neo4j_uri=os.environ["MENHIR_TEST_NEO4J_URI"],
        canonical_self_binding_mode="off", inferred_self_mode="off",
        recall_rerank_enabled=False, recall_rerank_auto_download=False, **over,
    )


async def _ingest(services: Any) -> None:
    ingest = services.ingest_service
    session = new_session("a0-user")
    for namespace, text in TURNS:
        queued = await ingest.queue_episode_for_enrichment(
            episode=text, session=session, source="test", namespace=namespace)
        await ingest._process_pending_episode(queued.episode_id)
        for _ in range(240):
            rows = ingest.graph_adapter.neo4j.execute(
                "MATCH (q:Episodic {uuid: $u}) RETURN q.processing_state AS s",
                params={"u": queued.episode_id})
            if rows[0]["s"] == "READY":
                break
            await asyncio.sleep(0.25)
        else:
            raise AssertionError(f"episode {queued.episode_id} never reached READY")


async def _run_queries(services: Any, reset: Any = None) -> list[dict[str, Any]]:
    """`reset()` restores the fixed graph. `build_context` has no `update_access` switch and its
    internal recall touches `last_accessed` (Neo4j server `datetime()`, memory_queries.py
    `touch_retrieved_nodes`), which feeds the recency term of later queries; resetting after each
    build_context keeps every query on the fixed graph without changing what is under test."""
    out: list[dict[str, Any]] = []
    for namespace, query in QUERIES:
        # The configured tuning, as the backend and build_context pass it; the default config has
        # no similarity floor (#1185).
        recalled = await services.recall_service.recall(
            query, preset=QueryPreset.KNOWLEDGE, limit=10, namespace=namespace,
            update_access=False, tuning=services.context_builder.retrieval_tuning)
        context = await services.context_builder.build_context(
            query, max_tokens=2000, preset=QueryPreset.KNOWLEDGE, include_scores=False,
            namespace=namespace)
        if reset is not None:
            reset()
        history = await services.recall_service.recall_history(query, namespace=namespace, limit=30)
        out.append({
            "namespace": namespace, "query": query,
            "recall": _to_jsonable(recalled),
            "context": _to_jsonable(context),
            "history": _to_jsonable(dataclasses.asdict(history)),
        })
    return out


# wall-clock text inside context prose: when the turn was said / ingested
SCRUB = ((r"said \d{4}-\d\d-\d\dT[\d:.]+Z", "said <ts>"),
         (r"  - \d{4}-\d\d-\d\dT[\d:.]+Z \|", "  - <ts> |"))


def _norm(obj: Any) -> Any:
    return normalize(obj, keep=KEEP, ts_keys=TS_KEYS, scrub=SCRUB, float_dp=4)


def _diff_paths(a: Any, b: Any, path: str = "") -> list[str]:
    """Where two normalized payloads differ, for a readable determinism-gate failure."""
    if type(a) is not type(b):
        return [f"{path}: {a!r:.120} != {b!r:.120}"]
    if isinstance(a, dict):
        return [d for k in sorted(set(a) | set(b)) for d in _diff_paths(a.get(k), b.get(k), f"{path}/{k}")]
    if isinstance(a, list):
        if len(a) != len(b):
            return [f"{path}: length {len(a)} != {len(b)}"]
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in _diff_paths(x, y, f"{path}[{i}]")]
    if a == b:
        return []
    if isinstance(a, str) and "\n" in a + b:
        # Long multi-line text (a context block): report the first line that differs, not a prefix.
        la, lb = a.splitlines(), b.splitlines()
        i = next((i for i, (x, y) in enumerate(zip(la, lb)) if x != y), min(len(la), len(lb)))
        return [f"{path} line {i}: {la[i] if i < len(la) else '<end>'!r:.200} != "
                f"{lb[i] if i < len(lb) else '<end>'!r:.200}"]
    return [f"{path}: {a!r:.160} != {b!r:.160}"]


GRAPH_PATH = GOLDEN_DIR / "recall_graph.json"
REBUILD_GRAPH_ENV = "MENHIR_REBUILD_RECALL_GRAPH"
# Every wall-clock read on the recall / build_context path sees this instant (see `frozen_clock`).
FROZEN_NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)


@contextlib.contextmanager
def frozen_clock(now: datetime = FROZEN_NOW) -> Iterator[None]:
    """Pin `datetime.now()` for the recall path.

    Recall reads the wall clock in: `menhir.domain.utils.days_ago` (the recency term of scoring, from
    `last_accessed`), `recall_pipeline` (`_now`, the as_of of the expiry / authority folds),
    `recall_policies._build_temporal_facts` and `scalar_state_service`. There is no injectable clock,
    so every `menhir.*` module-level `datetime` binding and the `datetime.datetime` attribute (for
    function-local `from datetime import datetime`) is swapped for a subclass whose `now()` is fixed.
    """
    real = datetime

    class _Frozen(real):  # type: ignore[misc,valid-type]
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001
            return now if tz is None else now.astimezone(tz)

    patched: list[tuple[Any, str]] = [(datetime_module, "datetime")]
    for name, module in list(sys.modules.items()):
        if name.startswith("menhir") and getattr(module, "datetime", None) is real:
            patched.append((module, "datetime"))
    for module, attr in patched:
        setattr(module, attr, _Frozen)
    try:
        yield
    finally:
        for module, attr in patched:
            setattr(module, attr, real)


def _build(provider: str, monkeypatch: pytest.MonkeyPatch):
    from menhir.core.bootstrap import build_memory_services

    return build_memory_services(_settings(provider, monkeypatch))


def _recall_mode(services: Any) -> tuple[bool, bool]:
    """(counting_enabled, count_match) as recall reads them, so populate keys Views the same way."""
    return (bool(services.recall_service.counting_enabled),
            bool(services.recall_service.counting_enabled
                 and getattr(services.graph_adapter, "counting_match_enabled", True)))


def _populate_for_recall(services: Any, repo: Any) -> None:
    """Plant the typed corpus keyed as recall reads it, with the embeddings production writes carry."""
    populate(services.graph_adapter, NS_ONE, mode=_recall_mode(services))
    _embed_assertions(repo, services.settings)


def _embed_assertions(repo: Any, settings: MemorySettings) -> None:
    """Give the planted assertions the `name_embedding` production writes carry: the observation lane
    matches only embedded assertions, so without this the fixture never yields a verdict (#1185)."""
    embed, version = make_view_embedder(settings), view_embedder_version(settings)
    assert embed is not None and version, "the deterministic provider must back the view embedder"
    assertions = TypedAssertionRepository(repo)
    progress: dict[str, int] = {}
    for _ in range(20):
        progress = assertions.backfill_assertion_embeddings(embed, embed_version=version)
        if not progress["remaining"]:
            return
        if not progress["embedded"]:
            break
    pytest.fail(f"assertion embedding backfill did not finish: {progress}")


# The embed stamp names the provider URL; the rebuild's ephemeral port would churn every rebuild.
_EMBED_PORT = re.compile(r"^http://127\.0\.0\.1:\d+/")


def _pin_embed_version(data: dict[str, Any]) -> dict[str, Any]:
    for node in data["nodes"]:
        version = node["props"].get("embed_version")
        if isinstance(version, str):
            node["props"]["embed_version"] = _EMBED_PORT.sub("http://127.0.0.1:0/", version)
    return data


def _fresh_ingest_and_export(repo: Any, provider: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from menhir.core.bootstrap import prepare_memory_runtime

    repo.execute("MATCH (n) DETACH DELETE n")
    services = _build(provider, monkeypatch)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(prepare_memory_runtime(services))
        loop.run_until_complete(_ingest(services))
        _populate_for_recall(services, repo)
    finally:
        loop.close()
    data = _pin_embed_version(export_graph(repo))
    namespaces = {n["props"].get("group_id") for n in data["nodes"]}
    assert {NS_ONE, NS_TWO} <= namespaces, "ingest produced no graph output"
    return data


def _graph_changes(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Readable node-property / count differences between two exports (node ids can shift)."""
    def by_uuid(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
        return {str(n["props"].get("uuid") or n["id"]): n["props"] for n in data["nodes"]}

    old, new = by_uuid(before), by_uuid(after)
    out = [f"nodes {len(old)} -> {len(new)}; relationships "
           f"{len(before['relationships'])} -> {len(after['relationships'])}"]
    for key in sorted(set(old) & set(new)):
        for prop in sorted(set(old[key]) | set(new[key])):
            if old[key].get(prop) != new[key].get(prop):
                out.append(f"{key}.{prop}: {str(old[key].get(prop))[:60]!r} -> {str(new[key].get(prop))[:60]!r}")
    return out[:40]


def _graph_keep(data: dict[str, Any]) -> list[str]:
    """Every uuid in the fixed graph stays verbatim: ids are fixture content, not run noise."""
    return sorted(set(_UUID_RE.findall(json.dumps(data))) | set(KEEP))


def _emit_c22_measurement(payload: dict[str, Any]) -> None:
    """Temporary C22 capture: only the hosted, fixed synthetic graph and only a mismatch."""
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.environ.get(UPDATE_ENV) == "1":
        return
    baseline_path = GOLDEN_DIR / "recall_results.json"
    if not baseline_path.exists():
        return
    baseline_bytes = baseline_path.read_bytes()
    actual_bytes = dump(payload).encode("utf-8")
    if actual_bytes == baseline_bytes:
        return

    def non_context_digest(value: dict[str, Any]) -> str:
        outside = {**value, "queries": [
            {key: item for key, item in query.items() if key != "context"}
            for query in value["queries"]
        ]}
        return hashlib.sha256(dump(outside).encode("utf-8")).hexdigest()

    # Normal pytest failure output clips the JSON diff; numbered short lines can be
    # parsed from the failed job log, and the hash detects any omitted or altered line.
    encoded = base64.b64encode(gzip.compress(actual_bytes, mtime=0)).decode("ascii")
    pieces = [encoded[start:start + 512] for start in range(0, len(encoded), 512)]
    print(
        f"C22_MEASURE_V1 chunks={len(pieces)} bytes={len(actual_bytes)} "
        f"sha256={hashlib.sha256(actual_bytes).hexdigest()} "
        f"baseline_sha256={hashlib.sha256(baseline_bytes).hexdigest()} "
        f"context_stripped_expected={non_context_digest(json.loads(baseline_bytes))} "
        f"context_stripped_actual={non_context_digest(payload)}"
    )
    for number, piece in enumerate(pieces):
        print(f"C22_MEASURE_PART {number:04d} {piece}")


def test_recall_frozen_on_fixed_graph(test_neo4j_repo, provider, monkeypatch):
    from menhir.core.bootstrap import prepare_memory_runtime

    if os.environ.get(REBUILD_GRAPH_ENV) == "1":
        write_graph(GRAPH_PATH, _fresh_ingest_and_export(test_neo4j_repo, provider, monkeypatch))
        pytest.fail(f"graph fixture {GRAPH_PATH.name} rebuilt; regenerate recall_results.json with "
                    f"{UPDATE_ENV}=1, review both diffs and rerun without the flags")
    if not GRAPH_PATH.exists():
        pytest.fail(f"missing graph fixture {GRAPH_PATH.name}; generate with {REBUILD_GRAPH_ENV}=1")
    data = read_graph(GRAPH_PATH)
    assertions = [n for n in data["nodes"] if "TypedAssertion" in n.get("labels", [])]
    assert assertions and all(n["props"].get("name_embedding") for n in assertions), (
        f"{GRAPH_PATH.name} has unembedded assertions, so recall misses their verdicts; "
        f"rebuild it with {REBUILD_GRAPH_ENV}=1"
    )

    # Nothing is ingested here. Schema bootstrap runs on the EMPTY database first (it would otherwise
    # recount edge_count on loaded nodes), then the fixed graph replaces whatever is there.
    test_neo4j_repo.execute("MATCH (n) DETACH DELETE n")
    services = _build(provider, monkeypatch)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(prepare_memory_runtime(services))
        load_graph(test_neo4j_repo, data)
        with frozen_clock():
            def reset() -> None:
                load_graph(test_neo4j_repo, data)

            first = loop.run_until_complete(_run_queries(services, reset))
            second = loop.run_until_complete(_run_queries(services, reset))
    finally:
        loop.close()

    def norm(obj: Any) -> Any:
        return normalize(obj, keep=_graph_keep(data), ts_keys=TS_KEYS, float_dp=4)

    # determinism gate: identical before anything is compared with a golden
    diffs = _diff_paths(norm(first), norm(second))
    assert not diffs, "recall output is not deterministic within one process:\n" + "\n".join(diffs[:20])
    verdicts = {(q["namespace"], q["query"]): [v["attribute"] for v in q["recall"]["authority_layer"] or ()]
                for q in first}
    # The museum question gets its counted total; nothing else clears the similarity floor (#1185).
    assert verdicts.pop((NS_ONE, "How many museum visits have I made?")) == ["museum_count"]
    assert not any(verdicts.values()), verdicts
    after = export_graph(test_neo4j_repo)
    assert after == data, "recall mutated the fixed graph:\n" + "\n".join(_graph_changes(data, after))
    payload = {"frozen_now": FROZEN_NOW.isoformat(), "queries": norm(first)}
    _emit_c22_measurement(payload)
    assert_matches_golden("recall_results", payload)


@pytest.mark.skipif(not os.environ.get("MENHIR_A0_RERANK_MODEL_DIR"),
                    reason="rerank-on variant needs MENHIR_A0_RERANK_MODEL_DIR (never downloaded)")
def test_recall_baseline_rerank_on(test_neo4j_repo, provider, monkeypatch):
    from menhir.core.bootstrap import build_memory_services, prepare_memory_runtime

    test_neo4j_repo.execute("MATCH (n) DETACH DELETE n")
    settings = dataclasses.replace(
        _settings(provider, monkeypatch), recall_rerank_enabled=True,
        recall_rerank_model_dir=os.environ["MENHIR_A0_RERANK_MODEL_DIR"])
    services = build_memory_services(settings)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(prepare_memory_runtime(services))
        loop.run_until_complete(_ingest(services))
        _populate_for_recall(services, test_neo4j_repo)
        first = loop.run_until_complete(_run_queries(services))
        second = loop.run_until_complete(_run_queries(services))
        diffs = _diff_paths(_norm(first), _norm(second))
        assert not diffs, "rerank-on recall is not deterministic within one process:\n" + "\n".join(
            diffs[:20])
        # No golden, for the same cross-ingest reason as test_recall_and_graph_baselines.
    finally:
        loop.close()
