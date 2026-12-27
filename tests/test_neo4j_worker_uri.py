"""Worker-to-Neo4j URI selection used by tests/conftest.py pytest_configure."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._neo4j_worker_uri import apply_worker_uri, select_worker_uri

URIS = "bolt://a:7687,bolt://b:7687,bolt://c:7687"


@pytest.mark.parametrize(
    ("worker", "expected"),
    [("gw0", "bolt://a:7687"), ("gw1", "bolt://b:7687"), ("gw2", "bolt://c:7687")],
)
def test_workers_map_to_their_index(worker: str, expected: str) -> None:
    assert select_worker_uri(URIS, worker) == expected


@pytest.mark.parametrize(("worker", "expected"), [("gw3", "bolt://a:7687"), ("gw7", "bolt://b:7687")])
def test_worker_index_wraps_around(worker: str, expected: str) -> None:
    assert select_worker_uri(URIS, worker) == expected


@pytest.mark.parametrize("worker", [None, ""])
def test_no_worker_uses_first_entry(worker: str | None) -> None:
    assert select_worker_uri(URIS, worker) == "bolt://a:7687"


@pytest.mark.parametrize("uris", [None, "", "  ", " , "])
def test_unset_or_empty_list_selects_nothing(uris: str | None) -> None:
    assert select_worker_uri(uris, "gw1") is None


def test_entries_are_stripped() -> None:
    assert select_worker_uri(" bolt://a:7687 , bolt://b:7687 ", "gw1") == "bolt://b:7687"


def test_apply_sets_uri_for_worker() -> None:
    env = {"MENHIR_TEST_NEO4J_URIS": URIS, "PYTEST_XDIST_WORKER": "gw2"}
    assert apply_worker_uri(env) == "bolt://c:7687"
    assert env["MENHIR_TEST_NEO4J_URI"] == "bolt://c:7687"


@pytest.mark.parametrize("uris", [None, ""])
def test_apply_leaves_uri_untouched_without_list(uris: str | None) -> None:
    env = {"MENHIR_TEST_NEO4J_URI": "bolt://keep:7687", "PYTEST_XDIST_WORKER": "gw1"}
    if uris is not None:
        env["MENHIR_TEST_NEO4J_URIS"] = uris
    assert apply_worker_uri(env) is None
    assert env["MENHIR_TEST_NEO4J_URI"] == "bolt://keep:7687"


INNER_CONFTEST = """
import os
from tests._neo4j_worker_uri import configure_worker_database

def pytest_configure(config):
    configure_worker_database(config, os.environ)
"""

# Every worker records its database while collecting. The first to run a test dies; the other stays
# alive until the replacement has started, so its database is never free to hand out.
INNER_TEST = """
import os, pathlib, pytest, time
LOG = pathlib.Path(__file__).parent
WORKER = os.environ["PYTEST_XDIST_WORKER"]
(LOG / WORKER).write_text(os.environ["MENHIR_TEST_NEO4J_URI"])

@pytest.mark.parametrize("n", range(4))
def test_it(n):
    try:
        with open(LOG / "dead", "x") as dead:
            dead.write(WORKER)
    except FileExistsError:
        deadline = time.monotonic() + 30
        while not (LOG / "gw2").exists() and time.monotonic() < deadline:
            time.sleep(0.05)
    else:
        os._exit(1)
"""


def test_a_replacement_worker_takes_over_the_dead_workers_database(tmp_path: Path) -> None:
    """Two workers and three databases: by number, the replacement gw2 would get the unused third."""
    (tmp_path / "conftest.py").write_text(INNER_CONFTEST, encoding="utf-8")
    inner = [tmp_path / "test_inner_1.py", tmp_path / "test_inner_2.py"]  # one file per worker
    for path in inner:
        path.write_text(INNER_TEST, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["MENHIR_TEST_NEO4J_URIS"] = URIS
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-n", "2", "--dist", "loadfile", "-p", "no:cacheprovider",
         f"--rootdir={tmp_path}", *map(str, inner)],
        cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, text=True, timeout=50,
    )
    assert "replacing crashed worker" in done.stdout, done.stdout + done.stderr
    assert done.returncode == 1
    used = {name: (tmp_path / name).read_text() for name in ("gw0", "gw1", "gw2")}
    assert used["gw0"] != used["gw1"]
    assert used["gw2"] == used[(tmp_path / "dead").read_text()]
