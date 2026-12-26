"""Local tests for GitHub #883: keep the self entity when a namespace is erased."""

from __future__ import annotations

import contextlib
import re
import sqlite3
from unittest.mock import Mock

import pytest

from menhir.domain.self_identity import (
    inferred_self_uuid_for_namespace,
    self_uuid_for_namespace,
)
from menhir.infrastructure.erasure_fence import SealResult
from menhir.infrastructure.erasure_subjects import ErasureSubjectStore
from menhir.infrastructure.graph_operations import GraphOperationsJournal
from menhir.infrastructure.memory_queries_derived import DerivedErasureMixin
from menhir.infrastructure.namespace_erase_members import NamespaceMembers
from menhir.infrastructure.telemetry.store import McpTelemetryStore
from menhir.services.erasure_coordinator import ERASED, ErasureCoordinator

pytestmark = [pytest.mark.unit]

_SELF_FLAG = re.compile(r"coalesce\s*\(\s*e\.is_self\s*,\s*false\s*\)")
_SELF_EXCLUDED = re.compile(
    r"NOT\s+coalesce\s*\(\s*e\.is_self\s*,\s*false\s*\)"
    r"|coalesce\s*\(\s*e\.is_self\s*,\s*false\s*\)\s*=\s*false"
)
_DELETABLE = "$deletable_entity_uuids"


def _deletion_predicate(fragment: str, marker: str) -> str:
    flat = " ".join(fragment.split())
    end = flat.rindex(marker)
    start = flat.rindex("[e IN rest", 0, end) if marker == "AS doomed" else flat.rindex(
        "WITH e, unknown,", 0, end
    )
    return flat[start:end]


def _enclosing_parens(text: str, index: int) -> tuple[int, int]:
    depth = 0
    start = 0
    for i in range(index, -1, -1):
        if text[i] == ")":
            depth += 1
        elif text[i] == "(":
            if depth == 0:
                start = i
                break
            depth -= 1
    depth = 0
    for j in range(start, len(text)):
        if text[j] == "(":
            depth += 1
        elif text[j] == ")":
            depth -= 1
            if depth == 0:
                return start, j + 1
    raise AssertionError("unbalanced parentheses")


def _assert_self_excluded(predicate: str) -> None:
    assert _SELF_FLAG.search(predicate), "the deletion predicate must test is_self"
    matches = list(_SELF_EXCLUDED.finditer(predicate))
    assert matches, "the is_self test must exclude the anchored self"
    deletable = predicate.index(_DELETABLE)
    group_start, group_end = _enclosing_parens(predicate, deletable)
    assert not any(group_start <= m.start() < group_end for m in matches), (
        "the self exclusion must not sit inside the $deletable_entity_uuids OR group"
    )


@pytest.mark.parametrize(
    ("fragment", "marker"),
    [
        pytest.param(DerivedErasureMixin._DERIVED_ENTITY_MATCH, "AS doomed", id="doomed"),
        pytest.param(
            DerivedErasureMixin._NATIVE_DERIVED_ENTITY_MATCH, "AS removable", id="removable"
        ),
    ],
)
def test_both_derived_entity_fragments_exclude_the_anchored_self(fragment, marker):
    _assert_self_excluded(_deletion_predicate(fragment, marker))


class FakeAdapter:
    """Fake graph for a namespace erase; records the namespace delete only."""

    def __init__(self, *, members: list[str], namespace: str) -> None:
        self.members = list(members)
        self.deleted_namespaces: list[str] = []
        self.backend = Mock()
        fence = self.backend.erasure_fence.return_value
        fence.seal_namespace.return_value = SealResult(
            namespace_keys=[namespace], sealed_epoch=SEAL_EPOCH
        )

    def capture_namespace_uuids(self, group_id: str, *, namespace: str | None = None):
        return list(self.members)

    def capture_namespace_members(self, group_id: str, *, namespace: str | None = None):
        return NamespaceMembers(frozenset(self.members), frozenset(), 0)

    def live_node_uuids(self, uuids):
        return set()

    def namespace_reserved_episode_uuids(self, group_id: str, *, namespace: str | None = None):
        return []

    def delete_namespace(self, group_id: str, *, namespace: str | None = None, attempt=None):
        self.deleted_namespaces.append(group_id)
        return len(self.members)


SEAL_EPOCH = 7


@pytest.mark.parametrize("namespace", ["default", "team-one"])
@pytest.mark.parametrize(
    "self_uuid_for",
    [self_uuid_for_namespace, inferred_self_uuid_for_namespace],
    ids=["anchored", "inferred"],
)
def test_namespace_erase_keeps_self_out_of_the_denylist_and_allows_revisions(
    tmp_path, namespace, self_uuid_for
):
    db = tmp_path / "t.db"
    McpTelemetryStore(db_path=db)._ensure_ready()
    self_uuid = self_uuid_for(namespace)
    control = "erased-control-uuid"
    adapter = FakeAdapter(members=[self_uuid, control], namespace=namespace)
    coord = ErasureCoordinator(
        graph_adapter=adapter,
        journal=GraphOperationsJournal(db_path=db),
        subjects=ErasureSubjectStore(db_path=db),
    )

    out = coord.erase_namespace(namespace)

    assert out["reason"] == ERASED
    with contextlib.closing(sqlite3.connect(db)) as conn:
        denied = {
            row[0]
            for row in conn.execute("SELECT subject_value FROM erased_subject_denylist")
        }
    # Today fails here: the self uuid was inserted into the closure denylist.
    assert self_uuid not in denied
    assert control in denied
    store = McpTelemetryStore(db_path=db)
    assert store.record_memory_revision_unless_erased(
        node_uuid=self_uuid,
        field="content",
        old_value="a",
        new_value="b",
        changed_by="ingest",
        read_epoch=SEAL_EPOCH,
    ) is True
    with contextlib.closing(sqlite3.connect(db)) as conn:
        rows = conn.execute(
            "SELECT old_value, new_value FROM memory_revisions WHERE node_uuid = ?",
            (self_uuid,),
        ).fetchall()
    assert rows == [("a", "b")]
