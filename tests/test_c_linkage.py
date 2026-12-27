"""C calls into other files, and files nested deeper than Python's recursion limit."""

from __future__ import annotations

from pathlib import Path

import pytest

from menhir.infrastructure.polyglot_treesitter import is_treesitter_available
from menhir.infrastructure.project_scanner import ProjectScanner

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(not is_treesitter_available(), reason="tree-sitter-language-pack not installed"),
]

USE = '#include <linux/pool.h>\nint run(void) { return pool_get(1); }\n'
PROTO = "int pool_get(int n);\n"
REAL = "int pool_get(int n) { return n; }\n"
STUB = "static inline int pool_get(int n) { return 0; }\n"
HEADER = "include/linux/pool.h"

CASES: dict[str, tuple[dict[str, str], list[str]]] = {
    "defined_in_an_unrelated_folder": (
        {HEADER: PROTO, "mm/pool_impl.c": REAL, "fs/use.c": USE}, ["fs/use.c::run>mm/pool_impl.c::pool_get"]),
    "extern_and_attributes": (
        {HEADER: "extern struct p *pool_get(int n) __attribute__((pure));\n",
         "mm/impl.c": "struct p *pool_get(int n) { return 0; }\n", "fs/use.c": USE},
        ["fs/use.c::run>mm/impl.c::pool_get"]),
    "macros_around_the_names": (
        {HEADER: "extern int __must_check pool_get(int n);\nasmlinkage __visible void pool_put(void) __cold;\n"
                 "static inline void * __must_check pool_err(long e) { return 0; }\n",
         "mm/impl.c": REAL + "void pool_put(void) {}\n",
         "fs/use.c": "#include <linux/pool.h>\nvoid run(void) { pool_get(1); pool_put(); pool_err(1); }\n"},
        [f"fs/use.c::run>{HEADER}::pool_err", "fs/use.c::run>mm/impl.c::pool_get", "fs/use.c::run>mm/impl.c::pool_put"]),
    "prototype_in_the_calling_file": (
        {"a.c": PROTO + "int run(void) { return pool_get(1); }\n", "b.c": REAL}, ["a.c::run>b.c::pool_get"]),
    "header_included_by_a_header": (
        {"include/all.h": '#include "linux/pool.h"\n', HEADER: STUB, "use.c": USE.replace("<linux/pool.h>", '"all.h"')},
        [f"use.c::run>{HEADER}::pool_get"]),
    "headers_that_include_each_other": (
        {"a.h": '#include "b.h"\n', "b.h": '#include "a.h"\n' + PROTO, "x/impl.c": REAL,
         "use.c": USE.replace("<linux/pool.h>", '"a.h"')}, ["use.c::run>x/impl.c::pool_get"]),
    "stand_in_for_a_build_without_it": (
        {HEADER: f"#ifdef CONFIG_POOL\n{PROTO}#else\n{STUB}#endif\n", "mm/impl.c": REAL, "fs/use.c": USE},
        ["fs/use.c::run>mm/impl.c::pool_get"]),
    "static_definition_elsewhere": (
        {HEADER: PROTO, "mm/impl.c": "static " + REAL, "fs/use.c": USE}, []),
    "static_prototype_before_a_plain_definition": (
        {HEADER: PROTO, "mm/a.c": "static " + PROTO + REAL, "mm/b.c": REAL, "fs/use.c": USE},
        ["fs/use.c::run>mm/b.c::pool_get"]),
    "a_test_replaces_it": (
        {HEADER: PROTO, "mm/impl.c": REAL, "tests/fake_pool.c": REAL, "fs/use.c": USE, "tests/t.c": USE},
        ["fs/use.c::run>mm/impl.c::pool_get"]),
    "two_definitions": (
        {HEADER: PROTO, "mm/a.c": REAL, "mm/b.c": REAL, "fs/use.c": USE}, []),
    "two_programs_each_with_its_own": (
        {"one/util.h": PROTO, "one/util.c": REAL, "one/main.c": USE.replace("<linux/pool.h>", '"util.h"'),
         "two/util.h": PROTO, "two/util.c": REAL, "two/main.c": USE.replace("<linux/pool.h>", '"util.h"')},
        ["one/main.c::run>one/util.c::pool_get", "two/main.c::run>two/util.c::pool_get"]),
    "header_function_and_an_unrelated_definition": (
        {HEADER: STUB, "tools/other.c": REAL, "fs/use.c": USE}, [f"fs/use.c::run>{HEADER}::pool_get"]),
    "two_headers_define_it": (
        {HEADER: '#include "rt.h"\n#include "std.h"\n', "include/linux/rt.h": STUB, "include/linux/std.h": STUB,
         "fs/use.c": USE}, []),
    "nothing_declares_it": (
        {"tools/other.c": REAL, "fs/use.c": "#include <stdio.h>\nint run(void) { return pool_get(1); }\n"}, []),
    "header_declares_a_pointer": (
        {HEADER: "extern int (*pool_get)(int n);\n", "mm/impl.c": REAL, "fs/use.c": USE}, []),
    "name_in_parentheses": (
        {HEADER: "API int (pool_get) (int n);\n", "mm/impl.c": REAL, "fs/use.c": USE},
        ["fs/use.c::run>mm/impl.c::pool_get"]),
    "parameter_of_that_name": (
        {HEADER: PROTO, "mm/impl.c": REAL,
         "fs/use.c": "#include <linux/pool.h>\nint run(int (*pool_get)(int)) { return pool_get(1); }\n"}, []),
    "own_static_function": (
        {HEADER: PROTO, "mm/impl.c": REAL,
         "fs/use.c": "static int pool_get(int n) { return 2; }\nint run(void) { return pool_get(1); }\n"},
        ["fs/use.c::run>fs/use.c::pool_get"]),
    "cpp_caller": (
        {HEADER: PROTO, "mm/impl.c": REAL, "fs/use.cpp": USE}, []),
}


def _scan(root: Path, files: dict[str, str], max_symbols: int | None = None) -> list[str]:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    scan = ProjectScanner().scan(str(root), max_symbols=max_symbols)
    return sorted(f"{e.caller_path}>{e.callee_path}" for e in scan.call_edges)


@pytest.mark.parametrize("case", CASES)
def test_c_call_into_another_file(case: str, tmp_path: Path) -> None:
    files, expected = CASES[case]
    assert _scan(tmp_path, files) == expected


@pytest.mark.parametrize("hidden", [REAL, REAL + "int more(void) { return 1; }\n"])
def test_a_definition_past_the_symbol_cap_still_counts(hidden: str, tmp_path: Path) -> None:
    """The second definition has no node, but the call may mean it, so there is no link to the first."""
    files = {HEADER: PROTO, "a.c": REAL, "b.c": USE, "deep/er/z.c": hidden}
    assert _scan(tmp_path, files, max_symbols=2) == []


DEEP = 3000
DEEP_FILES = {
    "a.c": "int t = " + "(" * DEEP + "1" + ")" * DEEP + ";\n",
    "a.cpp": "int t = " + "(" * DEEP + "1" + ")" * DEEP + ";\n",
    "a.go": "package a\n\nvar t = " + "(" * DEEP + "1" + ")" * DEEP + "\n",
    "A.java": "class T { int t = " + "(" * DEEP + "1" + ")" * DEEP + "; }\n",
    "a.kt": "val t = " + "(" * DEEP + "1" + ")" * DEEP + "\n",
}


@pytest.mark.parametrize("name", DEEP_FILES)
def test_a_very_deeply_nested_file_does_not_stop_the_scan(name: str, tmp_path: Path) -> None:
    files = {name: DEEP_FILES[name], "b.c": "int g(void) { return 1; }\nint f(void) { return g(); }\n"}
    assert "b.c::f>b.c::g" in _scan(tmp_path, files)


def test_calls_inside_a_very_long_else_if_chain_are_found(tmp_path: Path) -> None:
    chain = "\nelse ".join(f"if (n == {i}) g();" for i in range(DEEP))
    files = {"a.c": f"void g(void) {{}}\nvoid f(int n) {{ {chain}\nelse last(); }}\nvoid last(void) {{}}\n"}
    assert _scan(tmp_path, files) == ["a.c::f>a.c::g", "a.c::f>a.c::last"]
