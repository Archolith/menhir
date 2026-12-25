"""TEMPORARY measurement: Neo4j transaction memory of the extra import and call links. Removed before review."""

import sys
import threading
import time

import pytest

from menhir.infrastructure.project_scanner import CallEdge, ImportEdge
from tests.infrastructure.test_gateb_structure_publication_online import _large_project, graph  # noqa: F401

pytestmark = [pytest.mark.online]

FILES, SYMBOLS = 1410, 5928


@pytest.mark.timeout(900)
@pytest.mark.parametrize("graph", ["neo4j"], indirect=True)
def test_memory(graph, capfd):  # noqa: F811
    repo, adapter, name, root, claim = graph
    adapter.bootstrap_phase_one()
    for imports, calls in ((4728, 6425), (4728, 10568), (4728, 15000)):
        repo.execute("MATCH (n:Entity {structure_project: $n}) DETACH DELETE n", {"n": name})
        for phase in ("first", "replace"):
            if phase == "replace":
                repo.execute(
                    "MATCH (p:Entity {structure_project: $n, structure_role: 'project'}) SET p.scanner_schema = 15",
                    {"n": name},
                )
            token = adapter.begin_structure_scan(claim)
            scan = _large_project(name, root, claim, token, files=FILES, symbols=SYMBOLS)
            paths = [f.rel_path for f in scan.files]
            scan.imports = [
                ImportEdge(paths[i % FILES], paths[(i + 1 + 7 * (i // FILES)) % FILES]) for i in range(imports)
            ]
            symbols = [f"{s.file_path}::{s.name}" for s in scan.symbols]
            scan.call_edges = [
                CallEdge(symbols[i % SYMBOLS], symbols[(i + 1 + 13 * (i // SYMBOLS)) % SYMBOLS]) for i in range(calls)
            ]
            peak, done = [0], threading.Event()

            def sample(peak=peak, done=done):
                while not done.is_set():
                    rows = repo.execute("SHOW TRANSACTIONS YIELD estimatedUsedHeapMemory AS m RETURN max(m) AS m")
                    peak[0] = max(peak[0], int(rows[0]["m"] or 0))
                    time.sleep(0.05)

            thread = threading.Thread(target=sample)
            thread.start()
            began, failure = time.monotonic(), ""
            try:
                adapter.write_project_structure(scan, "s", "u")
            except Exception as exc:  # the CI heap may be too small; say so and go on
                failure = type(exc).__name__
            finally:
                took = time.monotonic() - began
                done.set()
                thread.join()
            with capfd.disabled():
                print(
                    f"\nIMPMEM imports={imports} calls={calls} {phase} peakMB={peak[0] / 1e6:.0f} s={took:.1f} {failure}",
                    file=sys.stderr,
                )
