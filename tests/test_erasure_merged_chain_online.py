"""#902 online: a memory's text is erased after it was merged into B, and B into C.

C holds B's text as one marked block. While B was never rewritten, the block of A is nested in it and
is cut on its own. Once B was rewritten, no block names A; once C was, no block names anything. Both
engines, the production merge, compression and rehydration, a scripted model.
"""

from __future__ import annotations

import uuid as uuidlib
from typing import Any

import pytest

from menhir.infrastructure.graph_text_inventory import ABSORBED_BLOCK_SEPARATOR
from tests._erasure_canary import find_markers, graph_records, new_canary
from tests.test_erasure_compressed_holder_online import _Rig, rig  # noqa: F401

pytestmark = pytest.mark.online

C_TEXT = "The last memory's own text"
B_TEXT = "The middle memory's own text"


class _Chain:
    """Runs the shared rig's operations on a named memory."""

    def __init__(self, rig: _Rig) -> None:  # noqa: F811
        self.rig = rig
        self.a = rig.seed("")
        self.b = rig.seed(B_TEXT)
        self.c = rig.seed(C_TEXT)

    def write(self, uid: str, text: str) -> None:
        self.rig.repo.execute(
            "MATCH (e:Entity {uuid: $u}) SET e.content = $c", params={"u": uid, "c": text}
        )

    def merge(self, gone: str, keep: str) -> None:
        self.rig.repo.execute(
            "MATCH (e:Entity) WHERE e.uuid IN $us SET e.conflict_group_id = $g",
            params={"us": [gone, keep], "g": f"group-{gone}"},
        )
        self.rig.adapter.resolve_conflict_group(
            f"group-{gone}", "replace", keep_uuid=keep, remove_uuid=gone, namespace=self.rig.ns
        )
        assert gone in self.props(keep)["absorbed_from"]

    def compress(self, uid: str, summary: str) -> None:
        self.rig.repo.execute(
            "MATCH (e:Entity {uuid: $u}) SET e.last_accessed = $old",
            params={"u": uid, "old": "2020-01-01T00:00:00+00:00"},
        )
        self.rig.holder = uid
        self.rig.compress(summary)

    def rehydrate(self, uid: str, merged: str) -> None:
        self.rig.holder = uid
        self.rig.rehydrate(merged)

    def props(self, uid: str) -> dict[str, Any]:
        return self.rig.props(uid)

    def settle_rederive(self, uid: str) -> None:
        """What the re-derive job leaves behind: a memory that decay may compress again."""
        self.rig.repo.execute(
            "MATCH (e:Entity {uuid: $u}) REMOVE e.rederive_pending", params={"u": uid}
        )

    def come_back(self, uid: str) -> None:
        """A merged-away memory is active again."""
        self.rig.repo.execute(
            "MATCH (e:Entity {uuid: $u}) SET e.freshness = 'ACTIVE'", params={"u": uid}
        )

    def rewrite_twice(self, uid: str, text: str) -> None:
        """Compressed, woken up, compressed again: neither text of the memory has a block left."""
        self.compress(uid, text)
        self.rehydrate(uid, text)
        self.compress(uid, text)


@pytest.fixture
def chain(rig: _Rig) -> _Chain:  # noqa: F811
    return _Chain(rig)


def _nested(chain: _Chain, canary: str) -> None:
    chain.write(chain.a, f"first: {canary}")
    chain.merge(chain.a, chain.b)
    chain.merge(chain.b, chain.c)


def _rewritten_middle(chain: _Chain, canary: str) -> None:
    chain.write(chain.a, f"first: {canary}")
    chain.merge(chain.a, chain.b)
    chain.compress(chain.b, f"summary restating {canary}")
    chain.merge(chain.b, chain.c)


def test_middle_rewritten_then_merged(chain: _Chain) -> None:
    canary = new_canary("K902A")
    _rewritten_middle(chain, canary)

    chain.rig.erase(chain.a)

    assert chain.rig.leaks(canary) == []
    last = chain.props(chain.c)
    assert last["content"] == C_TEXT, last
    assert last["absorbed_from"] == [] and last["absorbed_via"] == [], last
    middle = chain.props(chain.b)
    # #1975: going back to its own text does not bring the merged-away memory back.
    assert middle["content"] == B_TEXT and middle["freshness"] == "GONE", middle


def test_later_erases_leave_the_clean_text(chain: _Chain) -> None:
    """The first erase removed the middle memory's block: nothing of it is left to erase again."""
    canary = new_canary("K902B")
    sibling = chain.rig.seed("a second memory merged into the middle one")
    chain.merge(sibling, chain.b)
    _rewritten_middle(chain, canary)
    chain.rig.erase(chain.a)

    chain.rig.erase(sibling)
    chain.rig.erase(chain.b)

    assert chain.rig.leaks(canary) == []
    assert chain.props(chain.c)["content"] == C_TEXT


def test_nested_block_goes_alone(chain: _Chain) -> None:
    canary = new_canary("K902C")
    _nested(chain, canary)

    chain.rig.erase(chain.a)

    assert chain.rig.leaks(canary) == []
    last = chain.props(chain.c)
    assert last["content"].startswith(C_TEXT + ABSORBED_BLOCK_SEPARATOR + chain.b), last
    assert last["content"].endswith(B_TEXT) and last["absorbed_from"] == [chain.b], last


def test_middle_rewritten_then_last_compressed(chain: _Chain) -> None:
    canary = new_canary("K902D")
    _rewritten_middle(chain, canary)
    chain.compress(chain.c, f"last summary restating {canary}")

    chain.rig.erase(chain.a)

    assert chain.rig.leaks(canary) == []
    last = chain.props(chain.c)
    assert last["content"] == C_TEXT and last["freshness"] == "ACTIVE", last


def test_nested_then_last_rewritten_twice(chain: _Chain) -> None:
    """The nested block was the only trace of the first memory, and the rewrites removed it."""
    canary = new_canary("K902E")
    _nested(chain, canary)
    chain.rewrite_twice(chain.c, f"restating {canary}")

    chain.rig.erase(chain.a)

    assert chain.rig.leaks(canary) == []
    last = chain.props(chain.c)
    assert not last.get("content") and last["rederive_pending"] is True, last


def test_nested_middle_erased_first_then_last_rewritten(chain: _Chain) -> None:
    canary = new_canary("K902F")
    _nested(chain, canary)
    chain.rig.erase(chain.b)
    assert canary in chain.props(chain.c)["content"]
    chain.settle_rederive(chain.c)
    chain.rewrite_twice(chain.c, f"restating {canary}")

    chain.rig.erase(chain.a)

    assert chain.rig.leaks(canary) == []


@pytest.mark.parametrize("rewrite_c", [False, True])
def test_three_merges(chain: _Chain, rewrite_c: bool) -> None:
    canary = new_canary("K902G")
    fourth = chain.rig.seed("The fourth memory's own text")
    _rewritten_middle(chain, canary)
    if rewrite_c:
        chain.compress(chain.c, f"last summary restating {canary}")
    chain.merge(chain.c, fourth)

    chain.rig.erase(chain.a)

    assert chain.rig.leaks(canary) == []
    content = chain.props(fourth)["content"]
    assert content.startswith("The fourth memory's own text"), content
    assert (C_TEXT in content) is not rewrite_c, content


def test_first_memory_already_gone_from_the_graph(chain: _Chain) -> None:
    canary = new_canary("K902H")
    _rewritten_middle(chain, canary)
    chain.rig.repo.execute(
        "MATCH (e:Entity) WHERE e.uuid IN $us DETACH DELETE e",
        params={"us": [chain.a, chain.b]},
    )

    chain.rig.erase(chain.a)

    assert find_markers(graph_records(chain.rig.repo), canary) == []
    assert chain.props(chain.c)["content"] == C_TEXT


def test_middle_from_before_the_link_property(chain: _Chain) -> None:
    canary = new_canary("K902I")
    chain.write(chain.a, f"first: {canary}")
    chain.merge(chain.a, chain.b)
    chain.compress(chain.b, f"summary restating {canary}")
    chain.rig.repo.execute(
        "MATCH (e:Entity {uuid: $u}) REMOVE e.absorbed_from", params={"u": chain.b}
    )
    chain.merge(chain.b, chain.c)

    chain.rig.erase(chain.a)

    assert chain.rig.leaks(canary) == []
    assert chain.props(chain.c)["content"] == C_TEXT


def test_first_memory_reaches_the_last_one_twice(chain: _Chain) -> None:
    """Merged directly, then again inside the middle memory after the last one was rewritten."""
    canary = new_canary("K902J")
    chain.write(chain.a, f"first: {canary}")
    chain.merge(chain.a, chain.b)
    chain.come_back(chain.a)
    chain.merge(chain.a, chain.c)
    chain.rewrite_twice(chain.c, f"restating {canary}")
    chain.merge(chain.b, chain.c)

    chain.rig.erase(chain.a)

    assert chain.rig.leaks(canary) == []
    # Blanked: the rewritten text can't be told apart from the first memory's.
    assert not chain.props(chain.c).get("content")


def test_text_merged_in_after_a_blank_survives_the_next_erase(chain: _Chain) -> None:
    canary = new_canary("K902K")
    second = chain.rig.seed("a source of the other branch")
    other = chain.rig.seed("the other branch")
    chain.write(chain.a, f"first: {canary}")
    chain.merge(chain.a, chain.b)
    chain.merge(second, other)
    chain.compress(chain.b, f"summary restating {canary}")
    chain.compress(other, "summary of the other branch")
    chain.merge(chain.b, chain.c)
    chain.merge(other, chain.c)
    chain.rewrite_twice(chain.c, f"restating {canary}")
    chain.rig.erase(chain.a)
    blank = chain.props(chain.c)
    assert not blank.get("content") and not blank.get("original_content"), blank
    assert blank["absorbed_from"] == [] and blank["absorbed_via"] == [], blank
    chain.settle_rederive(chain.c)
    chain.merge(chain.rig.seed("merged in later"), chain.c)

    chain.rig.erase(second)

    assert chain.rig.leaks(canary) == []
    assert "merged in later" in chain.props(chain.c)["content"]


def test_text_merged_in_after_a_shared_scrub_survives_the_next_erase(chain: _Chain) -> None:
    canary = new_canary("K902L")
    _rewritten_middle(chain, canary)
    episodes = [str(uuidlib.uuid4()) for _ in range(2)]
    chain.rig.repo.execute(
        """
        MATCH (e:Entity {uuid: $c}) UNWIND $eps AS u
        CREATE (:Episodic {uuid: u, name: u, group_id: $ns, namespace: $ns,
                           content: 'an episode'})-[:MENTIONS {uuid: u + '-m', group_id: $ns}]->(e)
        """,
        params={"c": chain.c, "eps": episodes, "ns": chain.rig.ns},
    )
    chain.rig.erase(episodes[0])
    scrubbed = chain.props(chain.c)
    assert scrubbed and not scrubbed.get("content"), scrubbed
    assert not scrubbed.get("absorbed_from") and not scrubbed.get("absorbed_via"), scrubbed
    chain.settle_rederive(chain.c)
    chain.merge(chain.rig.seed("merged in later"), chain.c)

    chain.rig.erase(chain.a)

    assert chain.rig.leaks(canary) == []
    assert "merged in later" in chain.props(chain.c)["content"]


def test_memory_merged_back_into_its_own_source(chain: _Chain) -> None:
    """A goes into B, comes back and takes B in, then goes into C."""
    canary = new_canary("K902M")
    chain.write(chain.a, f"first: {canary}")
    chain.merge(chain.a, chain.b)
    chain.compress(chain.b, f"summary restating {canary}")
    chain.come_back(chain.a)
    chain.merge(chain.b, chain.a)
    chain.merge(chain.a, chain.c)

    chain.rig.erase(chain.a)

    assert chain.rig.leaks(canary) == []
    assert chain.props(chain.c)["content"] == C_TEXT


def test_own_older_copy_does_not_hide_that_the_text_restates_the_source(chain: _Chain) -> None:
    """C ends up holding a block headed by its own id, beside rewritten text of its own."""
    canary = new_canary("K902N")
    chain.write(chain.a, f"first: {canary}")
    chain.merge(chain.a, chain.c)
    chain.come_back(chain.a)
    chain.merge(chain.a, chain.b)
    chain.compress(chain.c, f"summary restating {canary}")
    chain.merge(chain.c, chain.b)
    chain.come_back(chain.c)
    chain.compress(chain.c, f"second summary restating {canary}")
    chain.merge(chain.b, chain.c)
    assert ABSORBED_BLOCK_SEPARATOR + chain.c in chain.props(chain.c)["content"]

    chain.rig.erase(chain.a)

    assert chain.rig.leaks(canary) == []


def test_erasing_an_unrelated_memory_changes_nothing(chain: _Chain) -> None:
    _rewritten_middle(chain, "plain words")
    before = chain.props(chain.c)

    chain.rig.erase(chain.rig.seed("something else"))

    assert chain.props(chain.c) == before
