"""Default-silo parity for startup pin lists, counts and receipt version inputs."""

from __future__ import annotations

from collections.abc import Iterator
import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from menhir.core.backend_runtime import RuntimeProvider
from menhir.domain.session import new_session
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.memory_queries import MemoryQueryRepository


class _QueryRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.calls.append((query, params))
        return []


@pytest.mark.unit
@pytest.mark.parametrize(
    ("namespace", "bindings"),
    [(None, None), ("default", ["default", ""]), ("", ["default", ""]),
     ("SampleTeam", ["SampleTeam"]), ("sampleteam", ["sampleteam"])],
)
def test_pin_list_counts_and_version_bind_the_same_scope(namespace, bindings) -> None:
    store = _QueryRecorder()
    repo = MemoryQueryRepository(store)
    assert repo.fetch_flagged_memories(workspace="SampleProject", namespace=namespace, limit=1) == []
    assert repo.fetch_flagged_pin_counts(workspace="SampleProject", namespace=namespace) == {}
    empty_digest = hashlib.sha256(b"").hexdigest()[:16]
    assert repo.fetch_flagged_memory_bootstrap_version(
        workspace="SampleProject", namespace=namespace,
    ) == f"workspace:sampleproject:0:{empty_digest}"

    assert len(store.calls) == 3
    for query, params in store.calls:
        assert "n.bootstrap_scope IN $allowed_scopes" in query
        assert "$tenant_namespaces" in query
        assert params["allowed_scopes"] == ["general", "workspace:sampleproject"]
        actual_bindings = params["tenant_namespaces"]
        if bindings is None:
            assert actual_bindings is None
        else:
            # The transition accepts both stored spellings. Binding order is not policy.
            assert sorted(actual_bindings) == sorted(bindings)
    assert store.calls[0][1]["limit"] == 1
    assert "limit" not in store.calls[1][1] and "limit" not in store.calls[2][1]


@pytest.fixture(params=["neo4j", "falkor"])
def pin_store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    with FalkorLiteRepository(tmp_path / "startup-pin-parity.rdb") as store:
        yield store


@pytest.fixture
def startup_pins(pin_store):
    tag = f"test-pin-{uuid4().hex}"
    project_scope = f"workspace:{tag}"
    # Cover a queue-style namespace-only row and older group-only rows so
    # neither a namespace-only nor a group-only predicate can satisfy the matrix.
    rows = (
        ("legacy-general", "default", None, "general", 30),
        ("empty-project", "", "", project_scope, 30),
        ("group-only-project", None, "", project_scope, 10),
        ("named-project", "SampleTeam", "SampleTeam", project_scope, 40),
        ("lower-general", None, "sampleteam", "general", 20),
        ("different-project", "", "", f"workspace:other-{tag}", 99),
    )
    try:
        for label, stamp, group, scope, priority in rows:
            pin_store.execute(
                """
                CREATE (:Episodic {uuid: $uuid, test_tag: $tag, name: $label, content: $label,
                                   namespace: $stamp, group_id: $group, user_flagged: true,
                                   bootstrap_scope: $scope, pin_priority: $priority,
                                   scope: 'PERSISTENT', freshness: 'ACTIVE', memory_retired: false})
                """,
                {"uuid": f"{tag}-{label}", "tag": tag, "label": label, "stamp": stamp, "group": group,
                 "scope": scope, "priority": priority},
            )
        yield tag, project_scope
    finally:
        pin_store.execute("MATCH (n {test_tag: $tag}) DETACH DELETE n", {"tag": tag})


@pytest.mark.online
@pytest.mark.asyncio
async def test_startup_pin_version_matches_full_list_across_scopes(pin_store, startup_pins) -> None:
    tag, project_scope = startup_pins
    backend = RuntimeProvider(SimpleNamespace(graph_adapter=MemoryGraphAdapter(pin_store)), new_session(tag))
    default_rows = ["empty-project", "legacy-general", "group-only-project"]
    all_project_rows = ["named-project", "empty-project", "legacy-general", "lower-general", "group-only-project"]

    # These are internal runtime arguments, not the external REST/MCP grammar.
    # Workspace selection is independent of explicit or omitted silo scope.
    for query, labels, counts in (
        ({"workspace": tag}, all_project_rows, {"general": 2, project_scope: 3}),
        ({"workspace": tag, "namespace": None}, all_project_rows, {"general": 2, project_scope: 3}),
        ({"workspace": tag, "namespace": "default"}, default_rows, {"general": 1, project_scope: 2}),
        ({"workspace": tag, "namespace": ""}, default_rows, {"general": 1, project_scope: 2}),
        ({"workspace": tag, "namespace": "SampleTeam"}, ["named-project"], {project_scope: 1}),
        ({"workspace": tag, "namespace": "sampleteam"}, ["lower-general"], {"general": 1}),
        ({}, ["legacy-general", "lower-general"], {"general": 2}),
        ({"namespace": "default"}, ["legacy-general"], {"general": 1}),
        ({"namespace": ""}, ["legacy-general"], {"general": 1}),
        ({"namespace": "SampleTeam"}, [], {}),
        ({"namespace": "sampleteam"}, ["lower-general"], {"general": 1}),
    ):
        ids = [f"{tag}-{label}" for label in labels]
        full = await backend.fetch_flagged_memories(limit=25, **query)
        limited = await backend.fetch_flagged_memories(limit=1, **query)
        counts_by_scope = await backend.fetch_flagged_pin_counts(**query)
        version = await backend.fetch_flagged_memory_bootstrap_version(**query)
        selection = project_scope if "workspace" in query else "general"
        expected_digest = hashlib.sha256("|".join(sorted(ids)).encode("utf-8")).hexdigest()[:16]
        assert [row["uuid"] for row in full] == ids, query
        assert [row["uuid"] for row in limited] == ids[:1], query
        assert counts_by_scope == counts, query
        assert version == f"{selection}:{len(ids)}:{expected_digest}", query
        assert version == await backend.fetch_flagged_memory_bootstrap_version(**query)
