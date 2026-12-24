"""Temporary measurement for #1487: time and heap one publication needs. Removed before merge."""

from __future__ import annotations

import sys
import threading
import time
from collections import defaultdict

import pytest

from menhir.infrastructure.neo4j import Neo4jRepository, Neo4jTransaction
from menhir.infrastructure.structure_queries_writes import StructureWritesMixin
from tests.infrastructure import test_gateb_structure_publication_online as gateb

pytestmark = [pytest.mark.online, pytest.mark.timeout(400)]
graph = gateb.graph


class _TooSlow(RuntimeError):
    pass


def _operators(plan) -> list[str]:
    found = [f"{plan['operatorType'].split('@')[0]}({str(plan.get('args', {}).get('Details', ''))[:90]})"]
    for child in plan.get("children", []):
        found += _operators(child)
    return found


@pytest.mark.parametrize(
    ("files", "symbols", "chunk", "budget"),
    [
        (2000, 18_700, None, 150), (2000, 18_700, 2000, 150), (3280, 26_000, 2000, 150),
        (5000, 26_000, 2000, 200), (3280, 42_000, 2000, 200),
    ],
)
def test_publication_heap(graph, monkeypatch, capfd, files, symbols, chunk, budget):
    repo, adapter, name, root, claim = graph
    adapter.bootstrap_phase_one()
    monkeypatch.setattr(StructureWritesMixin, "_rows_per_statement", chunk)
    probe = Neo4jRepository(uri=repo.uri, database="neo4j", user="neo4j", password=repo.password)
    peak, stop, lines = [0], threading.Event(), []
    spent: dict[str, list[float]] = defaultdict(lambda: [0, 0.0])
    deadline = [0.0]
    real = Neo4jTransaction.execute

    def timed(self, query, params=None, **options):
        if time.monotonic() > deadline[0]:
            raise _TooSlow
        started = time.monotonic()
        try:
            return real(self, query, params, **options)
        finally:
            key = " ".join(query.split())[:150]
            spent[key][0] += 1
            spent[key][1] += time.monotonic() - started
            if "MERGE (n:Entity {structure_project" in query and "symbol_kind" in query and not spent["plan"][0]:
                spent["plan"][0] = 1
                with probe._get_driver().session(database="neo4j") as session:
                    plan = session.run("EXPLAIN " + query, **{**params, "rows": params["rows"][:1]}).consume().plan
                lines.append(f"PLAN {_operators(plan)}")

    monkeypatch.setattr(Neo4jTransaction, "execute", timed)

    def sample() -> None:
        while not stop.wait(0.2):
            try:
                rows = probe.execute("SHOW TRANSACTIONS YIELD estimatedUsedHeapMemory AS h RETURN max(h) AS h", {})
                peak[0] = max(peak[0], int(rows[0]["h"] or 0))
            except Exception as error:  # noqa: BLE001
                lines.append(f"probe {type(error).__name__}")
                return

    lines.append(str(probe.execute(
        "SHOW INDEXES YIELD name, state, properties WHERE 'structure_path' IN properties "
        "RETURN name, state, properties", {})))
    thread = threading.Thread(target=sample, daemon=True)
    thread.start()
    failure = "ok"
    try:
        for schema in (None, 15):
            if schema is not None:
                repo.execute(
                    "MATCH (p:Entity {structure_project: $n, structure_role: 'project'}) "
                    "SET p.scanner_schema = $s", {"n": name, "s": schema},
                )
            token = adapter.begin_structure_scan(claim)
            spent.clear()
            peak[0], started = 0, time.monotonic()
            deadline[0] = started + budget
            try:
                adapter.write_project_structure(
                    gateb._large_project(name, root, claim, token, files=files, symbols=symbols), "s", "u"
                )
            except Exception as error:  # noqa: BLE001
                failure = f"{type(error).__name__} {str(error)[:160]}"
            lines.append(f"schema={schema} {time.monotonic() - started:.1f}s peak={peak[0] / 2**20:.0f}MB {failure}")
            slow = sorted(((v[1], v[0], k) for k, v in spent.items() if v[1] > 1), reverse=True)[:5]
            lines.extend(f"    {seconds:.1f}s x{calls} {key}" for seconds, calls, key in slow)
            if failure != "ok":
                break
    finally:
        stop.set()
        thread.join(5)
        with capfd.disabled():
            for line in lines:
                print(f"HEAP files={files} symbols={symbols} chunk={chunk} {line}", file=sys.stderr, flush=True)
