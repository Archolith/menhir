"""Which call links the scanner draws between Python functions, and which it leaves out (#908, #1353)."""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest

from menhir.infrastructure.project_scanner import FileEntry, ProjectScanner, _detect_cross_project_refs

_LIB = """
from contextlib import contextmanager
from typing import Iterator, Optional, Self

class Base:
    def ping(self): ...
    def me(self) -> Self: ...

class Store(Base):
    @property
    def parent(self) -> "Base": ...
    @parent.setter
    def parent(self, value): ...
    def get(self): ...
    @classmethod
    def make(cls) -> "Store":
        return cls()

def make_store() -> Store: ...

def maybe_store() -> Optional[Store]: ...

@contextmanager
def opened() -> Iterator[Store]:
    yield Store()

def helper(): ...

def other(): ...

DEFAULT = Store()
"""


def _links(root: Path, body: str, **files: str) -> set[str]:
    """What `use.py` calls, as `caller -> callee`, both without the package path."""
    sources = {
        "pyproject.toml": "[project]\nname='p'\n", "pkg/__init__.py": "from .lib import helper as exported\nfrom .app import app\n",
        "pkg/app.py": "from flask import Flask\napp = Flask()\ndef run(): ...\n",
        "pkg/lib.py": _LIB, "use.py": body, **{k.replace("__", "/", 1) + ".py": v for k, v in files.items()},
    }
    for path, text in sources.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8")
    return {
        f"{e.caller_path.split('::')[1]} -> {e.callee_path.split('::')[1]}"
        for e in ProjectScanner().scan(root).call_edges if e.caller_path.startswith("use.py")
    }


@pytest.mark.parametrize(
    ("body", "callee"),
    [
        ("from pkg.lib import Store\ndef f():\n    Store()\n", "Store"),
        ("from pkg import exported\ndef f():\n    exported()\n", "helper"),
        ("from pkg import lib\ndef f():\n    lib.helper()\n", "helper"),
        ("import pkg.lib\ndef f():\n    pkg.lib.helper()\n", "helper"),
        ("import pkg.lib as m\ndef f():\n    m.helper()\n", "helper"),
        ("from pkg.lib import *\ndef f():\n    helper()\n", "helper"),
        ("def f():\n    from pkg.lib import helper\n    helper()\n", "helper"),
        ("from pkg.lib import helper\nalias = helper\ndef f():\n    alias()\n", "helper"),
        ("from pkg.lib import Store\ndef f():\n    Store.make()\n", "Store.make"),
        ("from pkg.lib import Store\ndef f(s: Store):\n    s.get()\n", "Store.get"),
        ("from pkg.lib import Store\ndef f(s: 'Store | None' = None):\n    s.get()\n", "Store.get"),
        ("from pkg.lib import Store\ndef f(s: Store):\n    s.ping()\n", "Base.ping"),
        ("from pkg.lib import Store\ndef f(s: Store):\n    s.me().get()\n", "Store.get"),
        ("from pkg.lib import Store\ndef f(s: Store):\n    s.parent.ping()\n", "Base.ping"),
        ("from pkg.lib import make_store\ndef f():\n    s = make_store()\n    s.get()\n", "Store.get"),
        ("from pkg.lib import maybe_store\ndef f():\n    if s := maybe_store():\n        s.get()\n", "Store.get"),
        ("from pkg.lib import Store\ndef f(x):\n    s = None\n    if x:\n        s = Store()\n    s.get()\n", "Store.get"),
        ("from pkg.lib import opened\ndef f():\n    with opened() as s:\n        s.get()\n", "Store.get"),
        ("from pkg.lib import DEFAULT\ndef f():\n    DEFAULT.get()\n", "Store.get"),
    ],
)
def test_a_call_is_linked_through(tmp_path: Path, body: str, callee: str) -> None:
    assert f"f -> {callee}" in _links(tmp_path, body)


@pytest.mark.parametrize(
    "body",
    [
        "from pkg.lib import helper\ndef f(helper):\n    helper()\n",
        "from pkg.lib import helper\ndef f():\n    for helper in []:\n        helper()\n",
        "from pkg.lib import helper, other\ndef f(x):\n    g = helper\n    if x:\n        g = other\n    g()\n",
        "from pkg.lib import Store\ndef f(s: Store | int, t: Store | Other):\n    t = open('x')\n    t.get()\n",
        "def f(s):\n    s.get()\n",
        "def f():\n    helper()\n",
        "from pkg.lib import Store\ndef f(s: Store):\n    s.parent()\n",
        "from pkg import app\ndef f():\n    app.run()\n",
        "from pkg.lib import Store\ncurrent = Store()\ndef swap(x):\n    global current\n    current = x()\ndef f():\n    current.get()\n",
        "from pkg.lib import helper\ndef f(x):\n    match x:\n        case {'a': 1, **helper}:\n            helper()\n",
        "from pkg.lib import Store\nclass S(Store):\n    if x:\n        def ping(self): ...\ndef f(s: S):\n    s.ping()\n",
        "from pkg.lib import *\nif x:\n    def helper(): ...\ndef f():\n    helper()\n",
        ("from pkg.lib import helper, other\ndef f():\n    g = helper\n    def swap():\n        nonlocal g\n"
        "        g = other\n    g()\n"),
        "from pkg.lib import helper\ndef h(): ...\nh = helper\ndef f():\n    h()\n",
        ("from pkg.lib import Store\nclass S(Store):\n    def g(self): ...\n    def set(self, g):\n        self.g = g\n"
        "def f(s: S):\n    s.g()\n"),
        "from pkg.lib import Store\ndef f(*s):\n    if s:\n        s = Store\n    s.make()\n",
        "from elsewhere import Thing\nfrom pkg.lib import Store\nclass S(Thing, Store): ...\ndef f(s: S):\n    s.get()\n",
    ],
    ids=["parameter", "loop", "two-values", "reassigned", "untyped", "no-import", "property",
         "same-name-submodule", "global", "match-rest", "conditional-method", "conditional-function",
         "nonlocal", "rebound-function", "replaced-method", "varargs", "outside-base"],
)
def test_a_call_that_is_not_certain_gets_no_link(tmp_path: Path, body: str) -> None:
    assert _links(tmp_path, body) == set()


def test_only_an_awaited_coroutine_has_its_result(tmp_path: Path) -> None:
    body = """
from pkg.lib import Store
async def make() -> Store: ...
def f():
    make().get()
async def g():
    (await make()).get()
"""
    assert _links(tmp_path, body) == {"f -> make", "g -> make", "g -> Store.get"}


def test_a_class_alias_means_the_method_and_not_a_function_of_the_same_name(tmp_path: Path) -> None:
    body = "def _p(): ...\nclass S:\n    def _p(self): ...\n    p = _p\ndef f(s: S):\n    s.p()\n"
    assert _links(tmp_path, body) == {"f -> S._p"}


@pytest.mark.timeout(20)
def test_modules_that_star_import_each_other_do_not_stall_the_scan(tmp_path: Path) -> None:
    """Each lookup of an unknown name once doubled at every level, 40 levels deep."""
    names = [f"m{n}" for n in range(6)]
    files = {
        f"pkg__{name}": "".join(f"from .{other} import *\n" for other in names if other != name)
        + f"def in_{name}():\n    return len([])\n"
        for name in names
    }
    assert _links(tmp_path, "from pkg.m0 import *\ndef f():\n    in_m5()\n    len([])\n", **files) == {"f -> in_m5"}


def test_self_attributes_and_super(tmp_path: Path) -> None:
    body = """
from pkg.lib import Store
class Service(Store):
    def __init__(self, store: Store):
        self.store = store
        self.mixed = store
        self.mixed = open("x")
        self.unpacked = store
        self.unpacked, self.rest = open("x"), 1
    def get(self):
        super().get()
    def run(self):
        self.store.get()
        self.mixed.get()
        self.unpacked.get()
        self.ping()
"""
    assert _links(tmp_path, body) == {
        "Service.get -> Store.get", "Service.run -> Store.get", "Service.run -> Base.ping",
    }


def test_the_last_star_import_that_exports_a_name_wins(tmp_path: Path) -> None:
    links = _links(
        tmp_path, "from pkg.a import *\nfrom pkg.b import *\nfrom pkg.c import *\ndef f():\n    x()\n",
        pkg__a="def x(): ...\n", pkg__b="def x(): ...\n", pkg__c="__all__ = ['y']\ndef x(): ...\n",
    )
    assert links == {"f -> x"}
    edges = ProjectScanner().scan(tmp_path).call_edges
    assert [e.callee_path for e in edges if e.caller_path == "use.py::f"] == ["pkg/b.py::x"]


def test_an_extended_all_is_not_taken_as_complete(tmp_path: Path) -> None:
    links = _links(
        tmp_path, "from pkg.a import *\ndef f():\n    x()\n",
        pkg__a="__all__ = ['y']\n__all__ += ['x']\ndef x(): ...\n",
    )
    assert links == {"f -> x"}


def test_a_class_inside_a_method_does_not_change_the_outer_class(tmp_path: Path) -> None:
    body = """
from pkg.lib import Base, Store
class Outer(Base):
    def __init__(self):
        self.store = Store()
    @classmethod
    def build(cls):
        class Inner(Unknown):
            def __init__(self):
                self.store = Base()
                super().ping()
    def later(self):
        def done(store):
            self.kept = store
    def run(self):
        self.store.get()
        self.kept.get()
"""
    assert _links(tmp_path, body + "store = Store()\n") == {
        "Outer.__init__ -> Store", "Outer.build -> Base", "Outer.run -> Store.get",
    }


def test_two_bases_follow_pythons_lookup_order(tmp_path: Path) -> None:
    """Depth first would find Base.ping through Left before the override in Right."""
    body = """
from pkg.lib import Base
class Left(Base): ...
class Right(Base):
    def ping(self): ...
class Both(Left, Right):
    def run(self):
        self.ping()
"""
    assert _links(tmp_path, body) == {"Both.run -> Right.ping"}


def test_calls_in_nested_definitions_belong_to_the_function_around_them(tmp_path: Path) -> None:
    """#1353: one level deep was credited to the outer function, two levels deep to nobody."""
    body = """
from pkg.lib import Store, helper, other
def f():
    def one(store: Store):
        store.get()
        def two():
            helper()
    class Local:
        def run(self):
            other()
"""
    assert _links(tmp_path, body) == {"f -> Store.get", "f -> helper", "f -> other"}


def test_import_cycles_and_reexport_loops_end(tmp_path: Path) -> None:
    links = _links(
        tmp_path, "from pkg.a import x, y\ndef f():\n    x()\n    y()\n",
        pkg__a="from .b import x, y\ndef z(): ...\n", pkg__b="from .a import x, z as y\n",
    )
    assert links == {"f -> z"}


def test_an_attribute_has_the_same_type_whichever_function_is_read_first(tmp_path: Path) -> None:
    body = """
from pkg.lib import Store
class Other:
    def get(self): ...
store = Other()
def early(service: "Service"):
    service.other.get()
class Service:
    def __init__(self, store: Store, other: Other):
        self.store = store
        kept = self.store
        self.other = other
    def run(self):
        self.store.get()
"""
    assert _links(tmp_path, body) == {"early -> Other.get", "Service.run -> Store.get"}


def test_a_property_and_its_setter_give_one_link(tmp_path: Path) -> None:
    body = """
from pkg.lib import helper
class A:
    @property
    def v(self):
        helper()
    @v.setter
    def v(self, value):
        helper()
"""
    _links(tmp_path, body)
    calls = [(e.caller_path, e.callee_path) for e in ProjectScanner().scan(tmp_path).call_edges]
    assert calls.count(("use.py::A.v", "pkg/lib.py::helper")) == 1


@pytest.mark.parametrize(
    ("module", "reader"),
    [("_imports", "_read_text_for_scan"), ("", "_extract_symbols"), ("_calls", "_read_text_for_scan")],
    ids=["imports", "symbols", "calls"],
)
def test_a_file_that_vanishes_for_one_read_is_recorded_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str, reader: str
) -> None:
    """An editor's save can hide a file for an instant; the scan must neither fail nor claim it read it."""
    target = importlib.import_module(f"menhir.infrastructure.project_scanner{module}")
    read = getattr(target, reader)
    gone = [True]

    def flicker(path: Path, *rest: str) -> object:
        if gone and Path(path).name == "a.py":
            gone.clear()
            raise FileNotFoundError(path)
        return read(path, *rest)

    (tmp_path / "a.py").write_text("class A:\n    def f(self):\n        self.g()\n    def g(self): ...\n", encoding="utf-8")
    monkeypatch.setattr(target, reader, flicker)

    assert ProjectScanner().scan(tmp_path).import_sources_unread == ["a.py"]


def test_a_file_unread_while_looking_for_other_projects_is_recorded(tmp_path: Path) -> None:
    unread: list[str] = []
    assert _detect_cross_project_refs(tmp_path, [FileEntry("gone.py")], "p", unread) == []
    assert unread == ["gone.py"]
