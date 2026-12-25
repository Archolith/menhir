"""TEMPORARY measurement: Neo4j transaction memory per CALLS edge. Removed before review."""

import sys
import threading
import time

import pytest

from menhir.infrastructure.project_scanner import CallEdge
from tests.infrastructure.test_gateb_structure_publication_online import _large_project, graph  # noqa: F401

pytestmark = [pytest.mark.online]


@pytest.mark.timeout(900)
def test_memory(graph, capfd):  # noqa: F811
    repo, adapter, name, root, claim = graph
    adapter.bootstrap_phase_one()
    for fan in (1, 2, 4):
        repo.execute("MATCH (n:Entity {structure_project: $n}) DETACH DELETE n", {"n": name})
        for phase in ("first", "replace", "same"):
            if phase == "replace":
                repo.execute("MATCH (p:Entity {structure_project: $n, structure_role: 'project'}) SET p.scanner_schema = 15", {"n": name})
            token = adapter.begin_structure_scan(claim)
            scan = _large_project(name, root, claim, token, files=600, symbols=3900)
            files = [f.rel_path for f in scan.files][:300]
            scan.call_edges = [
                CallEdge(f"{path}::f{n}", f"{files[(i + k) % 300]}::f{(n + k) % 13}")
                for i, path in enumerate(files) for n in range(13) for k in range(1, fan + 1)
            ]
            peak, done = [0], threading.Event()

            def sample():
                while not done.is_set():
                    rows = repo.execute("SHOW TRANSACTIONS YIELD estimatedUsedHeapMemory AS m RETURN max(m) AS m")
                    peak[0] = max(peak[0], int(rows[0]["m"] or 0))
                    time.sleep(0.05)

            t = threading.Thread(target=sample)
            t.start()
            began = time.monotonic()
            try:
                adapter.write_project_structure(scan, "s", "u")
            finally:
                took = time.monotonic() - began
                done.set()
                t.join()
            with capfd.disabled():
                print(f"\nCALLMEM fan={fan} edges={len(scan.call_edges)} {phase} peakMB={peak[0] / 1e6:.0f} s={took:.1f}", file=sys.stderr)
