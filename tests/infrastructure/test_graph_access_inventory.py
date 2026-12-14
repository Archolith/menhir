"""Review new graph access sites with python scripts/graph_access_inventory.py.

Counts flag changes for inspection. The application-layer guard separately
rejects direct access. Run this test file as a script to print updated counts.
"""

from __future__ import annotations

import json
import runpy
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = Path(__file__).with_name("graph_access_inventory.json")
inventory = runpy.run_path(str(ROOT / "scripts" / "graph_access_inventory.py"))[
    "inventory"
]


def counts() -> dict[str, Counter[str]]:
    result: dict[str, Counter[str]] = defaultdict(Counter)
    for site in inventory(ROOT):
        if site.category in {
            "query",
            "driver",
            "transaction",
            "session",
            "graphiti",
            "construction",
            "schema",
        }:
            result[site.path][site.category] += 1
    return dict(result)


def test_graph_access_inventory() -> None:
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    changes = {
        path: dict(observed - Counter(expected.get(path, {})))
        for path, observed in counts().items()
        if observed - Counter(expected.get(path, {}))
    }
    assert not changes, (
        f"Review new access sites with scripts/graph_access_inventory.py: {changes}"
    )


def test_inventory_distinguishes_boundaries(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "probe.py").write_text(
        "from neo4j import GraphDatabase as DB\n"
        "driver = DB.driver(url)\n"
        "driver.session()\n"
        "graphiti.add_episode(data)\n"
        "self._repo.execute_write(work)\n"
        "tx.run(statement)\n"
        "connection.execute('SELECT 1')\n",
        encoding="utf-8",
    )
    assert {(s.line, s.category) for s in inventory(tmp_path)} == {
        (1, "import"),
        (2, "construction"),
        (2, "driver"),
        (3, "session"),
        (4, "graphiti"),
        (5, "transaction"),
        (6, "query"),
    }


if __name__ == "__main__":
    print(json.dumps(counts(), sort_keys=True, indent=2))
