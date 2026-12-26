"""A scan that remembers earlier ones gives what a fresh scan gives, and reads only what changed."""

from __future__ import annotations

import dataclasses
import os
import random
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure import (
    polyglot_treesitter,
    polyglot_treesitter_core,
    project_scanner,
    project_scanner_imports,
    scan_memory,
)
from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.infrastructure.project_scanner_core import ProjectScanResult
from menhir.infrastructure.scan_memory import ScanMemory, digest, memory_file

pytest.importorskip("tree_sitter")

FILES = {
    # Python: a re-export, a base class, a typed attribute, a cycle, a package attribute and a star import
    "app/__init__.py": "from .store import Store as MainStore\n",
    "app/store.py": (
        '"""Stores."""\nfrom .base import Base\n\nclass Store(Base):\n    def __init__(self) -> None:\n'
        "        self.helper = Helper()\n\n    def save(self) -> int:\n        return self.helper.run() + self.load()\n\n"
        "class Helper:\n    def run(self) -> int:\n        return 1\n"
    ),
    "app/base.py": "class Base:\n    def load(self) -> int:\n        return 2\n\ndef unused() -> None: ...\n",
    "app/main.py": (
        "import app\nfrom app import MainStore\nfrom app.names import *\nimport app.sub.deep\n\n"
        "def go(store: MainStore) -> int:\n    shared()\n    app.sub.deep.dive()\n    return store.save()\n\n"
        "def loop() -> int:\n    return loop() + go(MainStore())\n\n@app.route\ndef handler() -> None:\n    unknown.save()\n"
    ),
    "app/names.py": "from .cycle import shared\n__all__ = ['shared']\n",
    "app/cycle.py": "from . import names\n\ndef shared() -> None:\n    names.shared()\n",
    "app/sub/__init__.py": "",
    "app/sub/deep.py": "def dive() -> None: ...\n",
    "tests/test_main.py": "from app.main import go\n\ndef test_go() -> None:\n    go(None)\n",
    # C: a prototype in a header that another header includes, a static function and a companion file
    "c/main.c": '#include "all.h"\nstatic int own(void) { return 1; }\nint main(void) { return own() + add(1, 2) + twice(3); }\n',
    "c/all.h": '#include "math.h"\nstatic inline int twice(int a) { return add(a, a); }\n',
    "c/math.h": "int add(int a, int b);\nint missing(int a);\n",
    "c/math.c": '#include "math.h"\nint add(int a, int b) { return a + b; }\n',
    "c/other.c": '#include "math.h"\nint use(void) { return add(4, 5) + missing(1); }\n',
    "cpp/shape.hpp": "class Shape {\npublic:\n  int area();\n  int side;\n};\n",
    "cpp/shape.cpp": '#include "shape.hpp"\nint Shape::area() { return side; }\n',
    "cpp/use.cpp": '#include "shape.hpp"\nint total(Shape s) { return s.area(); }\n',
    # Go: a package in two files, and one imported by path
    "go.mod": "module example.com/m\n",
    "srv/a.go": 'package srv\n\nimport "example.com/m/db"\n\nfunc Start() { helper(); db.Open(); var c db.Conn; c.Close() }\n',
    "srv/b.go": "package srv\n\nfunc helper() {}\n",
    "db/db.go": "package db\n\ntype Conn struct{}\n\nfunc Open() {}\n\nfunc (c Conn) Close() {}\n",
    # Java and Kotlin
    "j/a/Service.java": (
        "package a;\nimport b.Repo;\nclass Service {\n  private Repo repo = new Repo();\n"
        "  int run() { return repo.find() + Util.one(); }\n}\n"
    ),
    "j/a/Util.java": "package a;\nclass Util { static int one() { return 1; } }\n",
    "j/b/Repo.java": 'package b;\npublic class Repo {\n  @GetMapping("/x")\n  public int find() { return 1; }\n}\n',
    "k/One.kt": "package k\n\nfun one() { two(); Box().open() }\n",
    "k/Two.kt": "package k\n\nfun two() {}\n\nclass Box { fun open() {} }\n",
    # Rust: modules, a use and an impl in another file
    "Cargo.toml": '[package]\nname = "r"\n',
    "src/lib.rs": "mod shapes;\nmod draw;\nuse shapes::Circle;\npub fn run() { let c = Circle::new(); c.area(); draw::paint(); }\n",
    "src/shapes.rs": "pub struct Circle;\nimpl Circle {\n  pub fn new() -> Circle { Circle }\n  pub fn area(&self) {}\n}\n",
    "src/draw.rs": "use crate::shapes::Circle;\npub fn paint() { Circle::new(); }\n",
    # TypeScript and JavaScript: an alias, a barrel, a default export, a class and CommonJS
    "tsconfig.json": '{"compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["web/lib/*"]}}}\n',
    "web/app.ts": (
        'import { load, Api } from "@lib/index";\nimport run from "./run";\nconst tools = require("./tools");\n'
        "export function start() { load(); run(); new Api().get(); tools.fix(); }\n"
    ),
    "web/lib/index.ts": 'export * from "./load";\nexport { Client as Api } from "./client";\n',
    "web/lib/load.ts": "export function load() { return 1; }\n",
    "web/lib/client.ts": "class Root { get() {} }\nexport class Client extends Root { put() { this.get(); } }\n",
    "web/run.ts": "export default function run() {}\n",
    "web/tools.js": "function fix() {}\nmodule.exports = { fix };\n",
    "web/routes.js": 'router.get("/a", h);\n',
    ".env": "PORT=8001\n",
}

#: One edit each, with the files it changes: what other files see of them, or how imports are resolved.
EDITS: dict[str, dict[str, str | None]] = {
    "a python function moves to a base class": {
        "app/base.py": "class Base:\n    def load(self) -> int:\n        return 2\n\n    def run(self) -> int: ...\n",
        "app/store.py": "from .base import Base\n\nclass Store(Base):\n    def save(self) -> int:\n        return self.run()\n",
    },
    "a re-export means another class": {
        "app/__init__.py": "from .base import Base as MainStore\n",
    },
    "a python module appears that shadows a name": {"app/sub/__init__.py": "def deep() -> None: ...\n"},
    "a submodule nothing names is removed": {"app/sub/deep.py": None},
    "a header stops declaring a function": {"c/math.h": "int missing(int a);\n"},
    "a header stops including another": {"c/all.h": "static inline int twice(int a) { return a; }\n"},
    "two files define the function": {
        "c/math.c": None, "c/one.c": "int add(int a, int b) { return 1; }\n",
        "c/two.c": "int add(int a, int b) { return 2; }\n",
    },
    "the missing function is defined": {"c/late.c": "int missing(int a) { return a; }\n"},
    "a function becomes static": {
        "c/math.c": '#include "math.h"\nstatic int add(int a, int b) { return a + b; }\n',
    },
    "a nearer header takes the include": {"cpp/c/shape.hpp": "", "c/shape.hpp": "", "cpp/shape.hpp": None},
    "a go function moves to another package": {"srv/b.go": "package srv\n", "db/more.go": "package db\n\nfunc helper() {}\n"},
    "a go package moves to another folder": {"db/db.go": None, "pkg/db/db.go": FILES["db/db.go"]},
    "a java class moves to another package": {
        "j/b/Repo.java": None, "j/c/Repo.java": "package c;\npublic class Repo { public int find() { return 1; } }\n",
    },
    "a kotlin function becomes private": {"k/Two.kt": "package k\n\nprivate fun two() {}\n\nclass Box { fun open() {} }\n"},
    "a rust module becomes a folder": {
        "src/draw.rs": None, "src/draw/mod.rs": "use crate::shapes::Circle;\npub fn paint() { Circle::new(); }\n",
    },
    "a barrel exports from another file": {
        "web/lib/index.ts": 'export * from "./other";\nexport { Client as Api } from "./client";\n',
        "web/lib/other.ts": "export function load() { return 2; }\n",
    },
    "an alias points elsewhere": {
        "tsconfig.json": '{"compilerOptions": {"baseUrl": ".", "paths": {"@lib/*": ["web/none/*"]}}}\n',
    },
    "a base class loses a method": {
        "web/lib/client.ts": "class Root {}\nexport class Client extends Root { put() {} }\n",
    },
    "files can no longer be parsed": {"app/store.py": "class Store(:\n", "web/run.ts": "export default function {{{\n"},
}


class _Project:
    def __init__(self, root: Path, state: Path) -> None:
        self.root = root
        self.memory = memory_file(state, root)
        self._clock = 1_700_000_000.0

    def write(self, files: dict[str, str | None]) -> None:
        for path, text in files.items():
            full = self.root / path
            if text is None:
                full.unlink()
                continue
            full.parent.mkdir(parents=True, exist_ok=True)
            full.write_text(text, encoding="utf-8")
            self._clock += 10  # long ago, so that times are trusted
            os.utime(full, (self._clock, self._clock))

    def scan(self, **limits: Any) -> ProjectScanResult:
        return ProjectScanner().scan(self.root, memory=ScanMemory(self.memory), **limits)

    def check(self, **limits: Any) -> ProjectScanResult:
        """Scan with memory, and compare every field with a scan without it."""
        remembered, fresh = self.scan(**limits), ProjectScanner().scan(self.root, **limits)
        for field in dataclasses.fields(ProjectScanResult):
            assert getattr(remembered, field.name) == getattr(fresh, field.name), field.name
        return remembered


@pytest.fixture
def settled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Trust the times of files written just now, whose change time a test cannot set."""
    monkeypatch.setattr(scan_memory, "_SETTLED_SECONDS", -1.0)


@pytest.fixture
def project(tmp_path: Path, settled: None) -> _Project:
    made = _Project(tmp_path / "project", tmp_path / "state")
    made.write(FILES)
    return made


@pytest.fixture
def parsed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The text of every file that is parsed from now on."""
    texts: list[str] = []
    assert polyglot_treesitter.is_treesitter_available()  # and its modules are loaded

    def noting(function: Any) -> Any:
        def call(text: str, *args: Any) -> Any:
            texts.append(text)
            return function(text, *args)
        return call

    python, tree = project_scanner_imports._parse_python, polyglot_treesitter_core._parse_tree
    for name, module in list(sys.modules.items()):
        if name.startswith("menhir.infrastructure."):
            if getattr(module, "_parse_python", None) is python:
                monkeypatch.setattr(module, "_parse_python", noting(python))
            if getattr(module, "_parse_tree", None) is tree:
                monkeypatch.setattr(module, "_parse_tree", noting(tree))
    return texts


def test_every_language_has_links_across_files(project: _Project) -> None:
    """The comparisons below mean something only when there is something to get wrong."""
    links = {(e.caller_path, e.callee_path) for e in project.check().call_edges}
    assert {
        ("app/main.py::go", "app/store.py::Store.save"),
        ("app/main.py::go", "app/sub/deep.py::dive"),
        ("c/main.c::main", "c/math.c::add"),
        ("cpp/use.cpp::total", "cpp/shape.cpp::Shape.area"),
        ("srv/a.go::Start", "srv/b.go::helper"),
        ("srv/a.go::Start", "db/db.go::Conn.Close"),
        ("j/a/Service.java::Service.run", "j/b/Repo.java::Repo.find"),
        ("k/One.kt::one", "k/Two.kt::two"),
        ("src/lib.rs::run", "src/draw.rs::paint"),
        ("src/draw.rs::paint", "src/shapes.rs::Circle.new"),
        ("web/app.ts::start", "web/lib/load.ts::load"),
        ("web/app.ts::start", "web/lib/client.ts::Root.get"),
        ("web/app.ts::start", "web/tools.js::fix"),
    } <= links


def test_an_unchanged_project_is_not_parsed_again(project: _Project, parsed: list[str]) -> None:
    project.scan()
    assert parsed
    parsed.clear()
    project.scan()
    assert parsed == []


@pytest.mark.parametrize(("path", "old", "new"), [
    ("app/base.py", "return 2", "return 2 + 0"),
    ("c/math.c", "a + b", "a + b + 0"),
    ("db/db.go", "func Open() {}", "func Open() { print(1) }"),
    ("j/b/Repo.java", "return 1", "return 2"),
    ("k/Two.kt", "fun two() {}", "fun two() { print(1) }"),
    ("src/shapes.rs", "{ Circle }", "{ let c = Circle; c }"),
    ("web/lib/load.ts", "return 1", "return 2"),
])
def test_an_edit_inside_a_function_reads_one_file(
    project: _Project, parsed: list[str], path: str, old: str, new: str
) -> None:
    project.scan()
    text = FILES[path].replace(old, new)
    assert text != FILES[path]
    project.write({path: text})
    parsed.clear()
    project.scan()
    assert parsed and set(parsed) == {text}
    project.check()


@pytest.mark.parametrize("edit", EDITS)
def test_an_edit_that_other_files_see(project: _Project, edit: str) -> None:
    before = project.scan()
    project.write(EDITS[edit])
    after = project.check()
    assert after.call_edges != before.call_edges or after.imports != before.imports
    changed = EDITS[edit]
    project.write({path: FILES.get(path) for path in changed})  # and back
    assert project.check().call_edges == before.call_edges


@pytest.mark.parametrize("seed", range(4))
def test_random_edits(project: _Project, seed: int) -> None:
    """Lines removed, repeated and swapped, and files removed, added and renamed, in any order."""
    chance = random.Random(seed)
    project.scan()
    for _ in range(25):
        files = {
            p.relative_to(project.root).as_posix(): p.read_text() for p in project.root.rglob("*") if p.is_file()
        }
        for _ in range(chance.randint(1, 3)):
            path = chance.choice(sorted(files))
            other = chance.choice(sorted(files))
            lines = files[path].splitlines(keepends=True) or ["\n"]
            at = chance.randrange(len(lines))
            kind = chance.choice(["cut", "repeat", "mix", "remove", "restore", "copy"])
            if kind == "cut":
                del lines[at]
            elif kind == "repeat":
                lines.insert(at, lines[at])
            elif kind == "mix":
                lines[at:at] = chance.sample(files[other].splitlines(keepends=True) or ["\n"], 1)
            elif kind == "copy":
                project.write({f"{os.path.dirname(other) or '.'}/{os.path.basename(path)}": files[path]})
                continue
            if kind == "remove" and len(files) > 15:
                project.write({path: None})
                break
            if kind == "restore":
                missing = chance.choice(sorted(FILES))
                project.write({missing: FILES[missing]})
                continue
            project.write({path: "".join(lines)})
        project.check()


def test_the_function_limit_moves_with_edits_elsewhere(project: _Project) -> None:
    for limit in (12, 30, 12, 45, 1000):
        project.check(max_symbols=limit)
    project.write({"app/base.py": FILES["app/base.py"] + "".join(f"def f{i}(): ...\n" for i in range(9))})
    project.check(max_symbols=45)
    project.check(max_symbols=45, max_files=20)


def test_a_change_of_the_scanner_rules_reads_everything_again(
    project: _Project, parsed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    project.scan()
    parsed.clear()
    monkeypatch.setattr(scan_memory, "_scanner_rules", lambda: "other rules")
    project.scan()
    assert len(set(parsed)) > 30
    parsed.clear()
    project.scan()
    assert parsed == []


def test_the_rules_follow_the_scanner_source(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Any edit of a module that reads files changes the rules, without a version to raise by hand."""
    copy = tmp_path / "infrastructure"
    shutil.copytree(Path(scan_memory.__file__).parent, copy, ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "domain").mkdir()
    shutil.copy(Path(scan_memory.__file__).parents[1] / "domain" / "utils.py", tmp_path / "domain")
    monkeypatch.setattr(scan_memory, "__file__", str(copy / "scan_memory.py"))
    rules = scan_memory._scanner_rules.__wrapped__
    before = rules()
    for name in ("polyglot_treesitter_c_linkage.py", "project_scanner_symbols.py", "scan_memory_links.py"):
        source = copy / name
        source.write_text(source.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
        assert rules() != before
        before = rules()


def test_the_same_content_with_another_time_is_not_parsed(project: _Project, parsed: list[str]) -> None:
    project.scan()
    project.write({path: FILES[path] for path in ("app/store.py", "c/math.c", "web/run.ts")})
    parsed.clear()
    project.check()
    remembered_part = parsed[: len(parsed) // 2]
    assert FILES["app/store.py"] not in remembered_part[:1]
    parsed.clear()
    project.scan()
    assert parsed == []


def test_a_file_written_during_the_scan_is_looked_at_again(
    tmp_path: Path, parsed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its time may not move with the next write, so only its content counts."""
    project = _Project(tmp_path / "project", tmp_path / "state")
    project.write({"a.py": "def one(): ...\n"})
    project.scan()
    times = (project.root / "a.py").stat()
    (project.root / "a.py").write_text("def two(): ...\n")
    os.utime(project.root / "a.py", ns=(times.st_atime_ns, times.st_mtime_ns))
    assert [s.name for s in project.scan().symbols] == ["two"]


def test_a_failed_scan_leaves_the_memory_as_it_was(
    project: _Project, parsed: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    project.scan()
    project.write({"app/base.py": "class Base: ...\n"})
    with monkeypatch.context() as broken:
        broken.setattr(project_scanner, "_link_calls", lambda *args: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            project.scan()
    parsed.clear()
    project.check()


def test_a_second_scan_at_the_same_time_runs_without_memory(project: _Project) -> None:
    project.scan()
    with ScanMemory(project.memory) as first:
        assert first.active
        project.check()


@pytest.mark.parametrize("damage", ["not a database", "a broken value", "an unexpected class"])
def test_a_damaged_memory_costs_time_only(project: _Project, damage: str) -> None:
    project.scan()
    if damage == "not a database":
        project.memory.write_bytes(b"x" * 5000)
    else:
        value = b"p" + (b"cos\nsystem\n(S'exit 1'\ntR." if damage == "an unexpected class" else b"nonsense")
        with sqlite3.connect(project.memory) as db:
            db.execute("UPDATE parts SET value = ?", (value,))
        db.close()
    project.check()
    project.check()


def test_the_memory_file_is_private_and_belongs_to_one_checkout(project: _Project, tmp_path: Path) -> None:
    project.scan()
    if os.name == "posix":
        assert project.memory.stat().st_mode & 0o077 == 0
    assert memory_file(tmp_path / "state", tmp_path / "elsewhere") != project.memory


def test_digest_does_not_depend_on_order_or_line_numbers() -> None:
    import ast

    assert digest({"b": {3, 1}, "a": (1,)}) == digest({"a": [1], "b": {1, 3}})
    assert digest(ast.parse("x = 1")) == digest(ast.parse("\n\nx  = 1"))
    assert digest(["ab", "c"]) != digest(["a", "bc"])


def test_a_scan_without_memory_writes_nothing(project: _Project) -> None:
    ProjectScanner().scan(project.root)
    assert not project.memory.exists()


def test_a_forced_scan_reads_everything_and_remembers_it(project: _Project, parsed: list[str]) -> None:
    project.scan()
    parsed.clear()
    ProjectScanner().scan(project.root, memory=ScanMemory(project.memory, fresh=True))
    assert len(set(parsed)) > 30
    parsed.clear()
    project.scan()
    assert parsed == []
