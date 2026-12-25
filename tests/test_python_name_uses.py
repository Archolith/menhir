"""Which functions the scanner says may have callers no call link shows."""

from __future__ import annotations

from pathlib import Path

from menhir.infrastructure.project_scanner import ProjectScanner

_LIB = """
import json
from functools import cache

class Store:
    @property
    def size(self): ...
    def save(self): ...
    def load(self): ...
    def dumps(self): ...
    def __len__(self): ...

def called(): ...
def on_event(): ...
def at_import(): ...
def aliased(): ...
def by_text(): ...
@cache
def forgotten(): ...
def countdown(n):
    return countdown(n - 1)
def list(): ...
def handler(): ...
@app.get("/health")
def health(): ...
"""

_USE = """
import json
import sys
from lib import aliased as other, at_import, called, forgotten, on_event

START = at_import()

def use(thing, handler):
    called()
    thing.save()
    thing.save()
    thing.size
    json.dumps(thing)
    list(thing)
    handler()
    register(on_event)
    other
    getattr(thing, "by_text")
"""


def _uses(root: Path, files: dict[str, str]) -> dict[str, tuple[int, int]]:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    return {row.name: (row.uses, row.unmatched) for row in ProjectScanner().scan(root).name_uses or []}


def test_a_name_is_counted_where_no_call_link_shows_who_uses_it(tmp_path: Path) -> None:
    assert _uses(tmp_path, {"lib.py": _LIB, "use.py": _USE}) == {
        "save": (2, 2),  # called on something of unknown type
        "size": (1, 0),  # a property that is read
        "on_event": (1, 0),  # passed on
        "at_import": (1, 0),  # called by module code
        "aliased": (1, 0),
        "by_text": (1, 0),
        "health": (1, 0),  # registered by its decorator
    }
    # Left out: `called` has a caller and no other use, `load`, `forgotten` and `countdown` (which only
    # calls itself) have no use, and `dumps`, `list` and `handler` are other things in use.py.


def test_a_function_with_a_caller_is_listed_when_other_calls_are_not_certain(tmp_path: Path) -> None:
    lib = "class A:\n    def run(self): ...\n"
    use = "from lib import A\ndef f():\n    A().run()\ndef g(x):\n    x.run()\n    x.y.run()\n"
    assert _uses(tmp_path, {"lib.py": lib, "use.py": use})["run"] == (3, 2)


def test_an_import_found_through_a_script_folder_is_a_use(tmp_path: Path) -> None:
    files = {
        "scripts/_shared.py": "def helper(): ...\ndef other(): ...\n",
        "scripts/run.py": "import _shared as s\nfrom _shared import helper\nhelper()\ns.other()\n",
        "scripts/star.py": "from _shared import *\nhelper()\nprint()\n",
    }
    assert _uses(tmp_path, files) == {"helper": (2, 0), "other": (1, 0)}


def _radius(*rows: tuple[str, bool, int], partial: bool = False) -> str:
    from menhir.mcp.tools.recall.query_structure import _format_blast_radius

    return _format_blast_radius(
        {
            "changed": ["a.py"], "directly_affected": [], "transitively_affected": [], "affected_tests": [],
            "cross_project_refs": [], "coverage": {"known": True, "partial_index": partial},
            "uncertain_callers": [
                {"function": name, "file": "a.py", "has_caller": has_caller, "uses": uses}
                for name, has_caller, uses in rows
            ],
        },
        "p",
    )


def test_blast_radius_says_which_callers_are_not_certain() -> None:
    out = _radius(("get", False, 900), ("Store.save", False, 2), ("run", True, 3), ("old", False, 0))
    assert "No caller found (uses of the name): Store.save (2), get (900)\n" in out
    assert "More calls possible (calls to an unknown target): run (3)\n" in out
    assert "No caller and no other use of the name found" in out and "): old\n" in out


def test_blast_radius_makes_no_claim_it_cannot_support() -> None:
    assert "Callers not certain" not in _radius() and "No caller" not in _radius()
    assert "No caller" not in _radius(("old", False, 0), partial=True), "an unread file may use it"
    assert "f9 (1) and 5 more" in _radius(*((f"f{i}", False, 1) for i in range(15)))
