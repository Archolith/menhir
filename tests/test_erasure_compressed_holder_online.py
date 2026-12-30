"""#902 online: text merged into a memory is erased after that memory was compressed.

Conflict resolution appends the losing memory's text to the kept one as a marked block. Decay then
replaces the kept memory's content with a model summary, which has no block to cut and can restate
the merged text. Both engines, the production merge, compression and rehydration, a scripted model;
the graphs start empty and are thrown away.
"""

from __future__ import annotations

import asyncio
import uuid as uuidlib
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.graph_text_inventory import ABSORBED_BLOCK_SEPARATOR
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.telemetry.store import telemetry_store
from menhir.services.erasure_coordinator import ErasureCoordinator
from menhir.services.lifecycle_service import LifecycleService
from tests._erasure_canary import find_markers, graph_records, new_canary, sqlite_hits
from tests._falkor_indexes import build_installed_indexes

pytestmark = pytest.mark.online

OWN = "The holder's own memory text"


class _Model:
    """Returns the scripted text for each compression or rehydration merge."""

    def __init__(self) -> None:
        self.text = ""

    async def compress_content(self, _content: str) -> str:
        return self.text

    async def merge_content(self, _existing: str, _context: str) -> str:
        return self.text


class _Rig:
    def __init__(self, repo: Any) -> None:
        self.repo = repo
        self.ns = f"compressed-{uuidlib.uuid4().hex[:8]}"
        self.db = Path(telemetry_store.db_path)
        telemetry_store._ensure_ready()
        self.adapter = MemoryGraphAdapter(neo4j=repo)
        self.coord = ErasureCoordinator(
            graph_adapter=self.adapter,
            journal=GraphOperationsJournal(db_path=self.db),
            subjects=ErasureSubjectStore(db_path=self.db),
        )
        self.model = _Model()
        self.lifecycle = LifecycleService(
            graph_adapter=self.adapter, graphiti_client=None, llm=self.model  # type: ignore[arg-type]
        )
        self.holder = self.seed(OWN)

    def seed(self, content: str, **extra: Any) -> str:
        uid = str(uuidlib.uuid4())
        self.repo.execute(
            """
            CREATE (:Entity {uuid: $u, name: $u, group_id: $ns, namespace: $ns,
                             scope: 'PERSISTENT', freshness: 'ACTIVE', content: $c, summary: '',
                             created_at: $old, last_accessed: $old})
            """,
            params={"u": uid, "ns": self.ns, "c": content, "old": "2020-01-01T00:00:00+00:00"},
        )
        for key, value in extra.items():
            self.repo.execute(
                f"MATCH (e:Entity {{uuid: $u}}) SET e.{key} = $v", params={"u": uid, "v": value}
            )
        return uid

    def props(self, uid: str | None = None) -> dict[str, Any]:
        rows = self.repo.execute(
            "MATCH (e:Entity {uuid: $u}) RETURN properties(e) AS p",
            params={"u": uid or self.holder},
        )
        return dict(rows[0]["p"]) if rows else {}

    def absorb(self, text: str) -> str:
        """Conflict resolution keeps the holder and merges a new memory's text into it."""
        gone, group = self.seed(text), str(uuidlib.uuid4())
        self.repo.execute(
            "MATCH (e:Entity) WHERE e.uuid IN $us SET e.conflict_group_id = $g",
            params={"us": [self.holder, gone], "g": group},
        )
        self.adapter.resolve_conflict_group(
            group, "replace", keep_uuid=self.holder, remove_uuid=gone, namespace=self.ns
        )
        assert gone in self.props()["absorbed_from"]
        return gone

    def compress(self, summary: str) -> None:
        self.model.text = summary
        node, state = self.props(), self.adapter.fetch_rehydration_state(self.holder)
        ok, _ = asyncio.run(self.lifecycle._compress_candidate(
            {"content": node["content"], "summary": node.get("summary"), "type": "SEMANTIC",
             "fence_key": state["fence_key"], "fence_epoch": state["fence_epoch"]},
            self.holder, 0,
        ))
        assert ok and self.props()["freshness"] == "COMPRESSED"

    def age(self) -> None:
        """Make the holder old enough to compress again."""
        self.repo.execute(
            "MATCH (e:Entity {uuid: $u}) SET e.last_accessed = $old",
            params={"u": self.holder, "old": "2020-01-01T00:00:00+00:00"},
        )

    def rehydrate(self, merged: str) -> None:
        self.model.text = merged
        assert asyncio.run(self.lifecycle.rehydrate_node(self.holder, "new context"))
        assert self.props()["content"] == merged

    def erase(self, uid: str) -> None:
        out = self.coord.erase_memory(uid, caller_namespace=self.ns)
        assert out["reason"] in {"erased", "graph_already_absent"}, out

    def leaks(self, canary: str) -> list[Any]:
        return find_markers(graph_records(self.repo), canary) + sqlite_hits(self.db, canary)


@pytest.fixture(params=["neo4j", "falkor"])
def rig(request, tmp_path):
    if request.param == "neo4j":
        yield _Rig(request.getfixturevalue("test_neo4j_repo"))
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "compressed.rdb", database="menhir_compressed_test")
    try:
        build_installed_indexes(repo)
        yield _Rig(repo)
    finally:
        repo.close(force=True)


def test_summary_written_over_the_merged_text_goes_back_to_the_holders_own_text(rig: _Rig) -> None:
    canary = new_canary("C902A")
    gone = rig.absorb(f"merged: {canary}")
    rig.compress(f"summary restating {canary}")

    rig.erase(gone)

    assert rig.leaks(canary) == []
    holder = rig.props()
    assert holder["content"] == OWN and holder["freshness"] == "ACTIVE", holder
    assert "compressed_summary_sha256" not in holder
    assert holder["rederive_pending"] is True and holder["absorbed_from"] == []


def test_text_merged_after_the_compression_goes_with_its_block(rig: _Rig) -> None:
    canary = new_canary("C902B")
    rig.compress("clean summary")
    gone = rig.absorb(f"merged: {canary}")

    rig.erase(gone)

    assert rig.leaks(canary) == []
    assert rig.props()["content"] == OWN


def test_only_the_erased_one_of_two_merged_memories_is_removed(rig: _Rig) -> None:
    canary = new_canary("C902C")
    gone, live = rig.absorb(f"merged: {canary}"), rig.absorb("the live one's text")
    rig.compress(f"summary restating {canary} and the live one")

    rig.erase(gone)

    assert rig.leaks(canary) == []
    holder = rig.props()
    assert holder["content"].startswith(OWN + ABSORBED_BLOCK_SEPARATOR + live), holder
    assert holder["content"].endswith("the live one's text")
    assert holder["absorbed_from"] == [live]


def test_content_rewritten_when_the_holder_was_woken_up_goes_back_to_its_own_text(
    rig: _Rig,
) -> None:
    canary = new_canary("C902D")
    gone = rig.absorb(f"merged: {canary}")
    rig.compress(f"summary restating {canary}")
    rig.rehydrate(f"woken text restating {canary}")

    rig.erase(gone)

    assert rig.leaks(canary) == []
    holder = rig.props()
    assert holder["content"] == OWN and holder["rederive_pending"] is True, holder
    assert "compressed_summary_sha256" not in holder


def test_merged_after_the_wake_up_then_both_erased(rig: _Rig) -> None:
    """Going back drops the second memory's block, so erasing it must not blank what is left."""
    canary, later = new_canary("C902I"), new_canary("C902J")
    gone = rig.absorb(f"merged: {canary}")
    rig.compress(f"summary restating {canary}")
    rig.rehydrate(f"woken text restating {canary}")
    second = rig.absorb(f"merged later: {later}")

    rig.erase(gone)
    assert rig.leaks(canary) == []
    holder = rig.props()
    assert holder["content"] == OWN and holder["absorbed_from"] == [], holder
    rig.erase(second)

    assert rig.leaks(later) == []
    assert rig.props()["content"] == OWN


def _replace_by_duplicate(rig: _Rig, text: str) -> None:
    """The production duplicate merge: the longer text of the absorbed duplicate wins."""
    rig.adapter.merge_entity(rig.holder, rig.seed(text), similarity=0.99, read_epoch=0)
    assert rig.props()["content"] == text


def test_content_replaced_by_a_longer_duplicate_goes_back_to_the_snapshot(rig: _Rig) -> None:
    canary = new_canary("C902K")
    gone = rig.absorb(f"merged: {canary}")
    _replace_by_duplicate(rig, "a duplicate's much longer text " * 20)

    rig.erase(gone)

    assert rig.leaks(canary) == []
    holder = rig.props()
    assert holder["content"] == OWN and holder["original_content"] == OWN, holder


def test_replaced_by_a_duplicate_then_compressed_is_blanked(rig: _Rig) -> None:
    """The compressed body has no block: it looks the same as text a model wrote over one."""
    gone = rig.absorb("merged text")
    _replace_by_duplicate(rig, "a duplicate's much longer text " * 20)
    rig.age()
    rig.compress("summary")

    rig.erase(gone)

    holder = rig.props()
    assert not holder.get("content") and not holder.get("original_content"), holder


def test_second_compression_leaves_no_clean_text_so_both_are_blanked(rig: _Rig) -> None:
    canary = new_canary("C902E")
    gone = rig.absorb(f"merged: {canary}")
    rig.compress(f"summary restating {canary}")
    rig.rehydrate(f"woken text restating {canary}")
    rig.age()
    rig.compress(f"second summary restating {canary}")

    rig.erase(gone)

    assert rig.leaks(canary) == []
    holder = rig.props()
    assert not holder.get("content") and not holder.get("original_content"), holder


def test_holder_without_the_link_is_found_by_the_block_in_its_original_text(rig: _Rig) -> None:
    """A holder from before ``absorbed_from`` and the compression marker existed."""
    canary = new_canary("C902F")
    gone = rig.absorb(f"merged: {canary}")
    rig.compress(f"summary restating {canary}")
    rig.repo.execute(
        "MATCH (e:Entity {uuid: $u}) REMOVE e.absorbed_from, e.compressed_summary_sha256",
        params={"u": rig.holder},
    )

    rig.erase(gone)

    assert rig.leaks(canary) == []
    holder = rig.props()
    assert not holder.get("content") and holder["original_content"] == OWN, holder


def test_merged_memory_already_gone_from_the_graph(rig: _Rig) -> None:
    canary = new_canary("C902G")
    gone = rig.absorb(f"merged: {canary}")
    rig.compress(f"summary restating {canary}")
    rig.repo.execute("MATCH (e:Entity {uuid: $u}) DETACH DELETE e", params={"u": gone})

    rig.erase(gone)

    assert find_markers(graph_records(rig.repo), canary) == []
    assert rig.props()["content"] == OWN


def test_uncompressed_holder_keeps_its_own_text_and_snapshot(rig: _Rig) -> None:
    canary = new_canary("C902H")
    gone = rig.absorb(f"merged: {canary}")

    rig.erase(gone)

    assert rig.leaks(canary) == []
    holder = rig.props()
    assert holder["content"] == OWN and holder["original_content"] == OWN, holder


def test_unrelated_compressed_memory_is_untouched(rig: _Rig) -> None:
    rig.absorb("kept text")
    rig.compress("summary")
    before = rig.props()

    rig.erase(rig.seed("something else"))

    assert rig.props() == before
