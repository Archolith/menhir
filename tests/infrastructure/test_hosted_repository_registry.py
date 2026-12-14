"""Hosted-repository registry (P3a): offline fake-store tests, online tests, MCP tier gate.

Offline, a fake store models the two nodes and the ALIAS_OF link and dispatches
on the registry's statements, the way ``tests/infrastructure/conftest.py``
models ``:ProjectIdentity``. Online, the same registry runs against a real
Neo4j test instance (``test_neo4j_repo``) and a real FalkorDBLite store, so
the Cypher and the uniqueness constraints are proven on both engines -- the
offline fake cannot decide either.
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import pytest

from menhir.domain.repository_identity import remote_key
from menhir.infrastructure.cypher_dialect import dialect_for
from menhir.infrastructure.hosted_repository_registry import (
    ensure_hosted_repository_schema,
    host_repository,
    is_hosted,
    list_hosted_repositories,
    unhost_repository,
)

REMOTE_URL = "https://github.com/example/widget.git"
REMOTE_KEY = remote_key(REMOTE_URL)


class FakeHostedStore:
    """In-memory :Repository/:RepositoryAlias store dispatching on statement shape."""

    cypher_engine = "neo4j"

    def __init__(self) -> None:
        self.repositories: dict[str, dict[str, Any]] = {}
        self.aliases: dict[tuple[str, str], dict[str, Any]] = {}
        self.links: dict[tuple[str, str], str] = {}
        self.constraints_created: list[str] = []
        self.executed: list[tuple[str, dict[str, Any]]] = []

    def _row(self, alias: dict[str, Any], repo: dict[str, Any]) -> dict[str, Any]:
        return {
            "repository_id": repo["repository_id"],
            "hosted": repo["hosted"],
            "hosted_at": repo.get("hosted_at"),
            "hosted_by": repo.get("hosted_by"),
            "unhosted_at": repo.get("unhosted_at"),
            "kind": alias["kind"],
            "key": alias["key"],
            "key_version": alias["key_version"],
            "raw": alias["raw"],
            "alias_key": alias["alias_key"],
            "observed_at": alias.get("observed_at"),
            "source": alias["source"],
        }

    def execute(self, query: str, params: dict[str, Any] | None = None, **_kw: Any) -> list[dict[str, Any]]:
        params = params or {}
        text = " ".join(str(query).split())
        self.executed.append((text, dict(params)))
        now = params.get("now") or "fake-now"

        if text.startswith("CREATE CONSTRAINT"):
            self.constraints_created.append(text)
            return []

        if "MERGE (a:RepositoryAlias" in text:
            ident = (params["kind"], params["key"])
            alias = self.aliases.get(ident)
            if alias is None:
                alias = {
                    "kind": params["kind"],
                    "key": params["key"],
                    "key_version": params["key_version"],
                    "alias_key": params["alias_key"],
                    "raw": params["raw"],
                    "observed_at": now,
                    "source": "operator",
                }
                self.aliases[ident] = alias
                repo = {
                    "repository_id": params["repository_id"],
                    "hosted": True,
                    "hosted_at": now,
                    "hosted_by": params["hosted_by"],
                    "unhosted_at": None,
                }
                self.repositories[repo["repository_id"]] = repo
                self.links[ident] = repo["repository_id"]
            else:
                alias.update(
                    alias_key=params["alias_key"], raw=params["raw"], observed_at=now
                )
                repo = self.repositories[self.links[ident]]
                repo.update(
                    hosted=True,
                    hosted_at=now,
                    hosted_by=params["hosted_by"],
                    unhosted_at=None,
                )
            return [self._row(alias, repo)]

        if "SET r.hosted = false" in text:
            ident = (params["kind"], params["key"])
            alias = self.aliases.get(ident)
            if alias is None:
                return []
            repo = self.repositories[self.links[ident]]
            repo.update(hosted=False, unhosted_at=now)
            return [self._row(alias, repo)]

        if "ORDER BY a.key" in text:
            rows = []
            for ident in sorted(self.aliases):
                if ident[0] != params.get("kind", "remote"):
                    continue
                repo = self.repositories[self.links[ident]]
                if params.get("include_unhosted") or repo["hosted"] is True:
                    rows.append(self._row(self.aliases[ident], repo))
            return rows

        if "RETURN coalesce(r.hosted, false) AS hosted" in text:
            ident = (params["kind"], params["key"])
            if ident not in self.aliases:
                return []
            return [{"hosted": self.repositories[self.links[ident]]["hosted"]}]

        raise AssertionError(f"unexpected statement: {text[:160]}")


@pytest.fixture
def store() -> FakeHostedStore:
    return FakeHostedStore()


def test_host_twice_is_one_repository(store: FakeHostedStore) -> None:
    first = host_repository(store, REMOTE_URL, hosted_by="operator-1")
    # A different spelling of the same remote (scp form, no .git) is the same key.
    second = host_repository(store, "git@github.com:example/widget", hosted_by="operator-2")

    assert first["repository_id"] == second["repository_id"]
    assert len(store.repositories) == 1
    assert len(store.aliases) == 1
    assert first["key"] == REMOTE_KEY == second["key"]
    assert second["hosted"] is True


@pytest.mark.parametrize(
    "bad_url",
    ["", "   ", "https://example.com:notaport/widget.git"],
)
def test_host_refuses_an_empty_remote_key(store: FakeHostedStore, bad_url: str) -> None:
    with pytest.raises(ValueError, match="empty remote key"):
        host_repository(store, bad_url, hosted_by="operator-1")
    assert store.repositories == {}


def test_unhost_then_is_hosted_false_and_list_excludes_it(store: FakeHostedStore) -> None:
    hosted = host_repository(store, REMOTE_URL, hosted_by="operator-1")
    assert is_hosted(store, REMOTE_KEY) is True

    unhosted = unhost_repository(store, REMOTE_URL)
    assert unhosted["repository_id"] == hosted["repository_id"]
    assert unhosted["hosted"] is False
    assert unhosted["unhosted_at"]

    assert is_hosted(store, REMOTE_KEY) is False
    assert list_hosted_repositories(store) == []
    everything = list_hosted_repositories(store, include_unhosted=True)
    assert [row["key"] for row in everything] == [REMOTE_KEY]
    assert everything[0]["hosted"] is False


def test_rehost_after_unhost_relists_the_same_repository(store: FakeHostedStore) -> None:
    first = host_repository(store, REMOTE_URL, hosted_by="operator-1")
    unhost_repository(store, REMOTE_URL)
    assert list_hosted_repositories(store) == []

    again = host_repository(store, REMOTE_URL, hosted_by="operator-2")
    assert again["repository_id"] == first["repository_id"]
    assert again["hosted"] is True
    assert is_hosted(store, REMOTE_KEY) is True
    assert [row["key"] for row in list_hosted_repositories(store)] == [REMOTE_KEY]
    assert len(store.repositories) == 1


def test_unhost_unknown_remote_is_a_clear_value_error(store: FakeHostedStore) -> None:
    with pytest.raises(ValueError, match="not found"):
        unhost_repository(store, REMOTE_URL)


def test_is_hosted_empty_or_unknown_key_is_false(store: FakeHostedStore) -> None:
    assert is_hosted(store, "") is False
    assert is_hosted(store, "   ") is False
    assert is_hosted(store, REMOTE_KEY) is False


def test_ensure_schema_creates_both_constraints(store: FakeHostedStore) -> None:
    ensure_hosted_repository_schema(store)
    created = " ".join(store.constraints_created)
    assert "repository_id_unique" in created
    assert "repository_alias_kind_key_unique" in created
    assert "structure_name_lock_unique" in created


def test_constraints_are_registered_for_both_backends() -> None:
    from menhir.infrastructure import falkor_schema
    from menhir.infrastructure.schema import (
        PHASE_ONE_REQUIRED_CONSTRAINTS,
        PHASE_ONE_REQUIRED_INDEXES,
    )

    assert "repository_id_unique" in PHASE_ONE_REQUIRED_INDEXES
    assert "repository_alias_kind_key_unique" in PHASE_ONE_REQUIRED_INDEXES
    assert (
        "repository_id_unique", "UNIQUENESS", "NODE", ("Repository",), ("repository_id",),
    ) in PHASE_ONE_REQUIRED_CONSTRAINTS
    assert (
        "repository_alias_kind_key_unique", "UNIQUENESS", "NODE",
        ("RepositoryAlias",), ("kind", "key"),
    ) in PHASE_ONE_REQUIRED_CONSTRAINTS
    # Falkor derives its native UNIQUE_NODES from PHASE_ONE_REQUIRED_CONSTRAINTS.
    assert ("Repository", ("repository_id",)) in falkor_schema.UNIQUE_NODES
    assert ("RepositoryAlias", ("kind", "key")) in falkor_schema.UNIQUE_NODES
    # Per-name serialisation lock used by lock_structure_project (Neo4j).
    assert "structure_name_lock_unique" in PHASE_ONE_REQUIRED_INDEXES
    assert (
        "structure_name_lock_unique", "UNIQUENESS", "NODE", ("StructureNameLock",), ("name",),
    ) in PHASE_ONE_REQUIRED_CONSTRAINTS
    assert ("StructureNameLock", ("name",)) in falkor_schema.UNIQUE_NODES


def _run_with_tier(tool: Any, tier: str, **kwargs: Any) -> str:
    from menhir.core.request_context import bind_request_tier, reset_request_tier

    token = bind_request_tier(tier)
    try:
        return str(asyncio.run(tool.execute(**kwargs)))
    finally:
        reset_request_tier(token)


def test_mcp_tools_call_the_backend_operations_not_the_registry() -> None:
    """The tools reach the registry only through backend ops (runtime or backend-client)."""
    from menhir.mcp.tools.ingest.ingest_project import (
        HostRepositoryTool,
        ListHostedRepositoriesTool,
        UnhostRepositoryTool,
    )

    calls: list[tuple[str, Any]] = []

    class FakeBackend:
        async def host_repository(self, remote_url: str, *, hosted_by: str = "") -> dict[str, Any]:
            calls.append(("host", remote_url))
            return {"key": "k", "repository_id": "r", "hosted_by": hosted_by, "hosted_at": "t"}

        async def unhost_repository(self, remote_url: str) -> dict[str, Any]:
            calls.append(("unhost", remote_url))
            raise ValueError("repository not found")

        async def list_hosted_repositories(
            self, *, include_unhosted: bool = False
        ) -> list[dict[str, Any]]:
            calls.append(("list", include_unhosted))
            return [{"key": "k", "repository_id": "r", "hosted": True}]

    fake = FakeBackend()
    host_tool = HostRepositoryTool()
    host_tool.get_backend = lambda: fake  # type: ignore[method-assign]
    assert "Hosted repository k" in asyncio.run(host_tool.endpoint(REMOTE_URL))
    unhost_tool = UnhostRepositoryTool()
    unhost_tool.get_backend = lambda: fake  # type: ignore[method-assign]
    with pytest.raises(Exception, match="not found"):
        asyncio.run(unhost_tool.endpoint(REMOTE_URL))
    list_tool = ListHostedRepositoriesTool()
    list_tool.get_backend = lambda: fake  # type: ignore[method-assign]
    assert "hosted repositories (1)" in asyncio.run(list_tool.endpoint(True))
    assert calls == [("host", REMOTE_URL), ("unhost", REMOTE_URL), ("list", True)]


def test_mcp_host_and_unhost_are_operator_tier_and_refuse_agent_callers() -> None:
    from menhir.mcp.tools.ingest.ingest_project import (
        HostRepositoryTool,
        ListHostedRepositoriesTool,
        UnhostRepositoryTool,
    )

    assert HostRepositoryTool.required_tier == "operator"
    assert HostRepositoryTool.oauth_scopes == ("menhir:admin",)
    assert UnhostRepositoryTool.required_tier == "operator"
    assert UnhostRepositoryTool.oauth_scopes == ("menhir:admin",)
    # List follows the read/list convention (list_todos, list_artifacts): readonly.
    assert ListHostedRepositoriesTool.required_tier == "readonly"
    assert ListHostedRepositoriesTool.oauth_scopes == ("menhir:read",)
    assert ListHostedRepositoriesTool.read_only_hint is True

    for tool in (HostRepositoryTool(), UnhostRepositoryTool()):
        result = _run_with_tier(tool, "agent", remote_url=REMOTE_URL)
        assert "cannot invoke" in result, result
        assert "operator" in result, result


# ---------------------------------------------------------------------------
# Online: real Neo4j test instance and real FalkorDBLite, both engines.
# ---------------------------------------------------------------------------


@pytest.fixture(params=["neo4j", "falkor"])
def graph_store(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "hosted-repository.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _unique_remote_url() -> str:
    return f"https://example.com/hosted-{uuid.uuid4().hex[:12]}/widget.git"


@pytest.mark.online
def test_online_host_twice_creates_exactly_one_repository(graph_store: Any) -> None:
    ensure_hosted_repository_schema(graph_store)
    url = _unique_remote_url()
    key = remote_key(url)

    first = host_repository(graph_store, url, hosted_by="online-test")
    second = host_repository(graph_store, url, hosted_by="online-test")

    assert first["repository_id"] == second["repository_id"]
    assert first["key"] == key
    repos = graph_store.execute(
        "MATCH (r:Repository {repository_id: $id}) RETURN count(r) AS n",
        params={"id": first["repository_id"]},
    )
    assert repos[0]["n"] == 1
    aliases = graph_store.execute(
        "MATCH (a:RepositoryAlias {kind: 'remote', key: $key}) RETURN count(a) AS n",
        params={"key": key},
    )
    assert aliases[0]["n"] == 1
    assert is_hosted(graph_store, key) is True


@pytest.mark.online
def test_online_unique_constraints_are_present(graph_store: Any) -> None:
    ensure_hosted_repository_schema(graph_store)
    if dialect_for(graph_store).native:
        # FalkorDB gets these constraints from the phase-one bootstrap (startup), not from
        # ensure_hosted_repository_schema; the bare test store has not run it.
        from menhir.infrastructure.falkor_schema import bootstrap_phase_one

        bootstrap_phase_one(graph_store, require_graphiti=False)
        rows = graph_store.execute("CALL db.constraints()")
        shapes = {
            (row.get("label"), tuple(sorted(row.get("properties") or [])))
            for row in rows
            if row.get("type") == "UNIQUE" and row.get("entitytype") == "NODE"
        }
        assert ("Repository", ("repository_id",)) in shapes
        assert ("RepositoryAlias", ("key", "kind")) in shapes
    else:
        rows = graph_store.execute(
            "SHOW CONSTRAINTS YIELD name, type, entityType, labelsOrTypes, properties "
            "WHERE name IN $names RETURN name, type, entityType, labelsOrTypes, properties",
            params={"names": ["repository_id_unique", "repository_alias_kind_key_unique"]},
        )
        by_name = {row["name"]: row for row in rows}
        assert set(by_name) == {"repository_id_unique", "repository_alias_kind_key_unique"}
        assert by_name["repository_id_unique"]["labelsOrTypes"] == ["Repository"]
        assert by_name["repository_id_unique"]["properties"] == ["repository_id"]
        assert by_name["repository_alias_kind_key_unique"]["labelsOrTypes"] == ["RepositoryAlias"]
        assert by_name["repository_alias_kind_key_unique"]["properties"] == ["kind", "key"]


@pytest.mark.online
def test_online_unhost_keeps_existing_project_identity_untouched(graph_store: Any) -> None:
    ensure_hosted_repository_schema(graph_store)
    url = _unique_remote_url()
    key = remote_key(url)
    project_id = f"hosted-test-{uuid.uuid4().hex[:12]}"
    graph_store.execute(
        "CREATE (:ProjectIdentity {project_id: $id, state: 'bound', "
        "canonical_root_path: $root, bound_repository: $repo})",
        params={"id": project_id, "root": "/srv/hosted-test", "repo": url},
    )
    try:
        host_repository(graph_store, url, hosted_by="online-test")
        unhost_repository(graph_store, url)

        assert is_hosted(graph_store, key) is False
        rows = graph_store.execute(
            "MATCH (p:ProjectIdentity {project_id: $id}) RETURN p.state AS state, "
            "p.canonical_root_path AS root, p.bound_repository AS repo",
            params={"id": project_id},
        )
        assert rows == [
            {"state": "bound", "root": "/srv/hosted-test", "repo": url}
        ]
    finally:
        graph_store.execute(
            "MATCH (p:ProjectIdentity {project_id: $id}) DETACH DELETE p",
            params={"id": project_id},
        )
