"""The plain type a written Rust struct field names."""

from __future__ import annotations

import time

import pytest

from menhir.infrastructure.polyglot_treesitter import _get_parser, is_treesitter_available
from menhir.infrastructure.polyglot_treesitter_rust_types import resolve_rust_field_type, rust_type_path
from menhir.infrastructure.polyglot_treesitter_rust_uses import rust_module_items

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "written",
    ["B", "&B", "&&B", "&mut B", "& mut B", "&'a B", "&'a mut B", "&'a &B", "&'a&'b mut B", "&mut &'a B"],
)
def test_reference_to_a_plain_type_names_that_type(written: str) -> None:
    assert resolve_rust_field_type(written, "src/a.rs", None, {"B"}) == ("src/a.rs", "B")


@pytest.mark.parametrize("written", ["m::B", "Vec<B>", "&[B]", "&'a", "&'aB"])
def test_other_written_types_name_nothing(written: str) -> None:
    assert resolve_rust_field_type(written, "src/a.rs", None, {"B", "a"}) is None


def test_repeated_references_are_read_in_linear_time() -> None:
    # An ambiguous lifetime/`mut` split doubles the work per repetition: 24 took about 8 s.
    written = "&'A" + "mut &'A" * 24 + "["
    started = time.perf_counter()
    assert resolve_rust_field_type(written, "src/a.rs", None, {"A"}) is None
    assert time.perf_counter() - started < 2


def test_parentheses_around_a_type_are_read_to_a_limit() -> None:
    assert rust_type_path("&(((m::B)))") == "m::B"
    started = time.perf_counter()
    assert rust_type_path("(" * 8000 + "B" + ")" * 8000) == ""
    assert time.perf_counter() - started < 2


@pytest.mark.skipif(not is_treesitter_available(), reason="tree-sitter-language-pack not installed")
def test_module_items_are_read_in_linear_time_past_a_nested_type() -> None:
    # Looking up the parent of every node, not only of items, took about 6 s.
    data = b"fn g(x: " + b"(" * 8000 + b"A" + b")" * 8000 + b") {}\n"
    parser = _get_parser("rust")
    assert parser is not None
    tree = parser.parse(data)
    started = time.perf_counter()
    items = rust_module_items(tree, data, lambda node: (), lambda node, text: ())
    assert time.perf_counter() - started < 2
    assert items.bodies[()].fns == {"g"}
