"""Recall and ingested-graph baselines (#727 A0, #576 M0).

Ingests a small fixed corpus through the real ingest path under the in-process loopback
`DeterministicProviderHandler` (no model, no network beyond 127.0.0.1), plants the typed scalar and
counted corpus, then freezes (a) the Graphiti-stage graph rows and (b) the ordered recall and
build_context output for a fixed query list.

Cross-encoder rerank is pinned OFF and auto-download OFF. A rerank-on variant is frozen only when a
model directory is configured in MENHIR_A0_RERANK_MODEL_DIR (skipped otherwise; nothing is fetched).

Determinism gate: the query list runs twice in one process and must be identical BEFORE the golden is
compared. Nothing is sorted to hide a tie.
"""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import os
import threading
from collections.abc import Iterator
from http.server import ThreadingHTTPServer
from typing import Any

import pytest

from menhir.config import MemorySettings
from menhir.core.backend_shared import _to_jsonable
from menhir.domain.recall import QueryPreset
from menhir.domain.session import new_session
from tests.e2e._harness.providers import (
    DeterministicProviderHandler,
    local_provider_environment,
)
from tests.view_baselines import corpus
from tests.view_baselines.normalize import normalize
from tests.view_baselines.test_stored_view_baselines_live import populate

cli = importlib.import_module("menhir.cli.ingest_replay")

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


@pytest.fixture
def provider() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), DeterministicProviderHandler)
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


async def _run_queries(services: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for namespace, query in QUERIES:
        recalled = await services.recall_service.recall(
            query, preset=QueryPreset.KNOWLEDGE, limit=10, namespace=namespace,
            update_access=False)
        context = await services.context_builder.build_context(
            query, max_tokens=2000, preset=QueryPreset.KNOWLEDGE, include_scores=False,
            namespace=namespace)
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
    return [] if a == b else [f"{path}: {a!r:.160} != {b!r:.160}"]


def _semantic(services: Any, namespace: str) -> dict[str, Any]:
    """`semantic_rows` lines are sorted JSON strings that embed uuids, so parse them and put them
    in an order that does not depend on the uuid values (the normalizer sorts with uuids blanked)."""
    import json

    rows = cli.semantic_rows(services.graph_adapter.neo4j, namespace)
    return {"nodes": [json.loads(r) for r in rows["nodes"]],
            "edges": [json.loads(r) for r in rows["edges"]]}


def test_recall_and_graph_baselines(test_neo4j_repo, provider, monkeypatch):
    from menhir.core.bootstrap import build_memory_services, prepare_memory_runtime

    test_neo4j_repo.execute("MATCH (n) DETACH DELETE n")
    services = build_memory_services(_settings(provider, monkeypatch))
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(prepare_memory_runtime(services))
        loop.run_until_complete(_ingest(services))
        populate(services.graph_adapter, NS_ONE)          # typed scalar + counted slots, Views rebuilt

        first = loop.run_until_complete(_run_queries(services))
        second = loop.run_until_complete(_run_queries(services))
        # determinism gate: identical before anything is compared with a golden
        diffs = _diff_paths(_norm(first), _norm(second))
        assert not diffs, "recall output is not deterministic within one process:\n" + "\n".join(
            diffs[:20])
        assert any(q["recall"] for q in first)

        graph = {ns: _semantic(services, ns) for ns in (NS_ONE, NS_TWO)}
        assert graph[NS_ONE]["nodes"] and graph[NS_TWO]["nodes"], "ingest produced no graph output"
        # NOT frozen (stop condition, see README): across fresh ingests the RELATES_TO `episodes`
        # order, the memory order in the context block and token_estimate differ, so no golden is
        # written. This test keeps only the in-process determinism gate above.
    finally:
        loop.close()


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
        populate(services.graph_adapter, NS_ONE)
        first = loop.run_until_complete(_run_queries(services))
        second = loop.run_until_complete(_run_queries(services))
        diffs = _diff_paths(_norm(first), _norm(second))
        assert not diffs, "rerank-on recall is not deterministic within one process:\n" + "\n".join(
            diffs[:20])
        # No golden, for the same cross-ingest reason as test_recall_and_graph_baselines.
    finally:
        loop.close()
