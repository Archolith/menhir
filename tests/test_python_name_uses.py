"""Which functions the scanner says may have callers no call link shows."""

from __future__ import annotations

from pathlib import Path

import pytest

from menhir.infrastructure.project_scanner import _MAX_CALLS_PER_SYMBOL, ProjectScanner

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
        "size": (1, 1),  # a property that is read
        "on_event": (1, 1),  # passed on
        "at_import": (1, 1),  # called by module code
        "aliased": (1, 1),
        "by_text": (1, 1),
        "health": (1, 1),  # registered by its decorator
    }
    # Left out: `called` has a caller and no other use, `load`, `forgotten` and `countdown` (which only
    # calls itself) have no use, and `dumps`, `list` and `handler` are other things in use.py.


def test_a_function_with_a_caller_is_listed_when_other_calls_are_not_certain(tmp_path: Path) -> None:
    lib = "class A:\n    def run(self): ...\n"
    use = "from lib import A\ndef f():\n    A().run()\ndef g(x):\n    x.run()\n    x.y.run()\n    return x.run\n"
    assert _uses(tmp_path, {"lib.py": lib, "use.py": use})["run"] == (4, 3)


def test_calls_past_the_link_cap_still_count(tmp_path: Path) -> None:
    lib = "".join(f"def f{i}(): ...\n" for i in range(_MAX_CALLS_PER_SYMBOL)) + "class A:\n    def save(self): ...\n"
    use = "from lib import *\ndef one():\n    A().save()\ndef many(x):\n"
    use += "".join(f"    f{i}()\n" for i in range(_MAX_CALLS_PER_SYMBOL)) + "    x.save()\n"
    assert _uses(tmp_path, {"lib.py": lib, "use.py": use})["save"] == (2, 1)


def test_a_class_body_uses_its_methods_by_bare_name(tmp_path: Path) -> None:
    lib = (
        "class A:\n    def _get(self): ...\n    size = property(_get)\n    def on_a(self): ...\n"
        "    HANDLERS = {'a': on_a}\n    def __hidden(self): ...\n    def go(self):\n        run(self.__hidden)\n"
        "    @property\n    def unread(self): ...\n    @unread.setter\n    def unread(self, value): ...\n"
    )
    assert _uses(tmp_path, {"lib.py": lib}) == {"_get": (1, 1), "on_a": (1, 1), "__hidden": (1, 1)}


def test_a_file_that_cannot_be_parsed_counts_every_word(tmp_path: Path) -> None:
    files = {"lib.py": "def helper(): ...\ndef other(): ...\n", "old.py": "print 'x'\nhelper()\nhelper()\n"}
    assert _uses(tmp_path, files) == {"helper": (1, 1)}


def test_an_absolute_import_works_when_the_root_is_the_package(tmp_path: Path) -> None:
    files = {"__init__.py": "", "a.py": "def f(): ...\n", "b.py": "from mypkg.a import f\nregister(f)\n"}
    assert _uses(tmp_path / "any-folder-name", files) == {"f": (1, 1)}


@pytest.mark.parametrize(
    ("lib", "use", "expected"),
    [
        ("class U:\n    def is_admin(self): ...\n", "from flask_login import user\nuser.is_admin()\n", {"is_admin": 1}),
        (
            "def fast(): ...\ndef slow(): ...\n",
            "try:\n    from lib import fast as impl\nexcept ImportError:\n    from lib import slow as impl\nimpl()\n",
            {"fast": 1, "slow": 1},
        ),
        (
            "class A:\n    @property\n    def size(self): ...\n    @size.setter\n    def size(self, value): ...\n"
            "    def plain(self): ...\n",
            "def f(a):\n    a.size = 3\n    a.plain = 3\n",
            {"size": 1},
        ),
        ("def save(): ...\n", "from lib import *\nsave()\ndef g(save): ...\n", {"save": 1}),
        ("def walk(n):\n    step = walk\n    step(n)\n    step(n)\n", "import lib\n", {"walk": 1}),
        # `b` calls each, so only the uses that no link shows are of interest.
        ("def reg(x): ...\ndef b():\n    reg(1)\n", "from lib import reg\n@reg(2)\ndef c(): ...\n", {"reg": 2}),
        ("def reg(x): ...\ndef b():\n    reg(1)\n", "from lib import reg\nif x:\n    def c():\n        reg(2)\n", {"reg": 2}),
    ],
    ids=["library-object", "two-imports", "setter", "star-and-parameter", "own-alias", "decorator", "conditional"],
)
def test_a_use_counts_when_in_doubt(tmp_path: Path, lib: str, use: str, expected: dict[str, int]) -> None:
    found = _uses(tmp_path, {"lib.py": lib, "use.py": use})
    assert {name: uses for name, (uses, _unmatched) in found.items() if name != "c"} == expected
    assert all(unmatched == 1 for _uses_, unmatched in found.values())


def test_a_call_dropped_by_the_link_cap_is_said(tmp_path: Path) -> None:
    names = [f"f{i}" for i in range(_MAX_CALLS_PER_SYMBOL + 1)]
    lib = "".join(f"def {name}(): ...\n" for name in names)
    use = "from lib import *\ndef many():\n" + "".join(f"    {name}()\n" for name in names)
    use += f"def one():\n    {names[-1]}()\n"
    assert _uses(tmp_path, {"lib.py": lib, "use.py": use}) == {names[-1]: (2, 1)}


def _radius(rows: list[tuple[str, bool, int]] | None, file: str = "a.py") -> str:
    from menhir.mcp.tools.recall.query_structure import _format_blast_radius

    uncertain = rows and [
        {"function": name, "file": file if i else "z.py", "has_caller": has_caller, "uses": uses}
        for i, (name, has_caller, uses) in enumerate(rows)
    ]
    return _format_blast_radius(
        {
            "changed": ["a.py"], "directly_affected": [], "transitively_affected": [], "affected_tests": [],
            "cross_project_refs": [], "coverage": {"known": True}, "uncertain_callers": uncertain,
        },
        "p",
    )


def test_blast_radius_says_which_callers_are_not_certain() -> None:
    out = _radius([("get", False, 900), ("Store.save", False, 2), ("run", True, 3), ("old", False, 0)])
    assert "No caller found (uses of the name): Store.save (2), get (900)\n" in out
    assert "More callers possible (uses with no known caller): run (3)\n" in out
    assert "No caller and no other use of the name found" in out and "): old\n" in out


def test_blast_radius_bounds_the_list_and_tells_namesakes_apart() -> None:
    assert "f9 (1) and 5 more" in _radius([(f"f{i}", False, 1) for i in range(15)])
    assert "z.py::main (1), a.py::main (1)" in _radius([("main", False, 1), ("main", False, 1)])


def test_blast_radius_tells_nothing_uncertain_from_not_counted() -> None:
    assert "not certain" not in _radius([]) and "No caller" not in _radius([])
    assert "indexed before Menhir counted them" in _radius(None)
