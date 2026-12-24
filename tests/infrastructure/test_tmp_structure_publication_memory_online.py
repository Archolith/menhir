"""Temporary measurement for #1487: heap one publication needs. Removed before merge."""

from __future__ import annotations

import threading
import time
import warnings

import pytest

from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.structure_queries_writes import StructureWritesMixin
from tests.infrastructure import test_gateb_structure_publication_online as gateb

pytestmark = [pytest.mark.online, pytest.mark.timeout(400)]
graph = gateb.graph


@pytest.mark.parametrize(
    ("files", "chunk"), [(1000, None), (1000, 2000), (2000, None), (2000, 2000), (3300, 2000), (5000, 2000)]
)
def test_publication_heap(graph, monkeypatch, files, chunk):
    repo, adapter, name, root, claim = graph
    adapter.bootstrap_phase_one()
    monkeypatch.setattr(gateb, "_MAX_KEY_FILES", files)
    monkeypatch.setattr(StructureWritesMixin, "_rows_per_statement", chunk)
    probe = Neo4jRepository(uri=repo.uri, database="neo4j", user="neo4j", password=repo.password)
    peak, stop, notes = [0], threading.Event(), []

    def sample() -> None:
        while not stop.wait(0.1):
            try:
                rows = probe.execute("SHOW TRANSACTIONS YIELD estimatedUsedHeapMemory AS h RETURN max(h) AS h", {})
                peak[0] = max(peak[0], int(rows[0]["h"] or 0))
            except Exception as error:  # noqa: BLE001
                notes.append(type(error).__name__)
                return

    thread = threading.Thread(target=sample, daemon=True)
    thread.start()
    out = []
    try:
        for schema in (None, 15):
            if schema is not None:
                repo.execute(
                    "MATCH (p:Entity {structure_project: $n, structure_role: 'project'}) "
                    "SET p.scanner_schema = $s", {"n": name, "s": schema},
                )
            token = adapter.begin_structure_scan(claim)
            peak[0], started = 0, time.monotonic()
            adapter.write_project_structure(gateb._project_at_the_cap(name, root, claim, token), "s", "u")
            out.append(f"{time.monotonic() - started:.1f}s/{peak[0] / 2**20:.0f}MB")
    finally:
        stop.set()
        thread.join(5)
        warnings.warn(f"HEAP files={files} chunk={chunk} {out} last_peak={peak[0] / 2**20:.0f}MB {notes[:1]}", stacklevel=1)
