"""#902: what a merge records about text the removed memory had itself taken in."""

from __future__ import annotations

from menhir.infrastructure.graph_text_inventory import (
    ABSORBED_BLOCK_SEPARATOR,
    absorbed_via_links,
)

A = "00000000-0000-4000-8000-00000000000a"
B = "00000000-0000-4000-8000-00000000000b"
C = "00000000-0000-4000-8000-00000000000c"
D = "00000000-0000-4000-8000-00000000000d"


def _block(uuid: str, text: str = "text") -> str:
    return f"{ABSORBED_BLOCK_SEPARATOR}{uuid}) on 2026-12-26 ---\n{text}"


def test_plain_target_adds_nothing() -> None:
    assert absorbed_via_links(C, {"content": "c"}, B, {"content": "b"}) == []


def test_nested_block_is_its_own_carrier() -> None:
    target = {"content": "b" + _block(A), "absorbed_from": [A]}
    assert absorbed_via_links(C, {"content": "c"}, B, target) == [f"{A}>{A}"]


def test_rewritten_target_is_the_carrier() -> None:
    target = {"content": "summary", "absorbed_from": [A]}
    assert absorbed_via_links(C, {"content": "c"}, B, target) == [f"{A}>{B}"]


def test_carrier_still_nested_is_kept_and_a_rewritten_one_is_replaced() -> None:
    via = [f"{A}>{B}"]
    nested = {"content": "c" + _block(B), "absorbed_from": [B], "absorbed_via": via}
    assert absorbed_via_links(D, {}, C, nested) == [f"{B}>{B}", f"{A}>{B}"]
    assert absorbed_via_links(D, {}, C, {**nested, "content": "summary"}) == [
        f"{B}>{C}", f"{A}>{C}",
    ]


def test_words_that_look_like_a_header_are_not_recorded() -> None:
    fake = f"b{ABSORBED_BLOCK_SEPARATOR}my private words) and more"
    assert absorbed_via_links(C, {}, B, {"content": fake, "original_content": fake}) == []


def test_source_the_keep_already_restates_marks_the_keep() -> None:
    keep = {"content": "rewritten", "absorbed_from": [A]}
    target = {"content": "b" + _block(A), "absorbed_from": [A]}
    assert absorbed_via_links(C, keep, B, target) == [f"{A}>{A}", f"{A}>{C}"]


def test_known_links_are_not_repeated() -> None:
    target = {"content": "summary", "absorbed_from": [A]}
    keep = {"content": "c", "absorbed_via": [f"{A}>{B}"]}
    assert absorbed_via_links(C, keep, B, target) == [f"{A}>{C}"]


def test_a_keep_that_comes_back_inside_another_memory_is_linked_to_it() -> None:
    target = {"content": "summary", "absorbed_from": [C]}
    links = absorbed_via_links(C, {"content": "c"}, B, target)
    assert links == [f"{C}>{B}"]
    keep = {"content": "c" + _block(B), "absorbed_from": [B], "absorbed_via": links}
    assert f"{C}>{B}" in absorbed_via_links(D, {"content": "d"}, C, keep)


def test_a_keep_is_not_its_own_carrier() -> None:
    target = {"content": "b" + _block(C), "absorbed_from": [C]}
    assert absorbed_via_links(C, {"content": "c"}, B, target) == []
