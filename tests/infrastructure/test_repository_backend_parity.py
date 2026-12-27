"""Live dual-engine repository workflow parity (#109, #1251-#1257).

Every test runs the same production-workflow steps against BOTH disposable
Neo4j and disposable FalkorDBLite via ``build_graph_backend(store)`` and
asserts identical shapes, refusal behavior, and durable read-back state:
TODO stale-close previews and reminder completion, candidate scrubbing and
promotion, verifier bindings/namespace fences/evidence, view-projection
repair receipts and fencing, orphan-cleanup safeguards, and artifact
reconciliation preparation (run twice: resume must be a stable no-op).
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from menhir.infrastructure.falkor import FalkorLiteRepository, encode_instant
from menhir.infrastructure.graph_backend import build_graph_backend
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.verifier_repository import (
    legacy_verifier_key_for,
    verifier_key_for,
)
from menhir.infrastructure.view_projection_repair import scalar_rebuild_repair_key

AWS = "AKIAIOSFODNN7EXAMPLE"
GITHUB = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


@pytest.fixture(params=["neo4j", "falkor"])
def matrix_store(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> Iterator[Neo4jRepository | FalkorLiteRepository]:
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    try:
        import redislite.falkordb_client  # noqa: F401
    except ImportError as exc:
        pytest.skip(f"falkordblite not installed on this host: {exc}")
    repo = FalkorLiteRepository(tmp_path / "repository-parity.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _instant(store: Any, dt: datetime) -> Any:
    """Engine-appropriate instant parameter for a stored ``created_at``."""
    if isinstance(store, FalkorLiteRepository):
        return encode_instant(dt.astimezone(UTC))
    return dt.astimezone(UTC)


def _one(store: Any, query: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    rows = store.execute(query, params or {})
    assert rows, f"expected a row for {query!r}"
    return dict(rows[0])


# ---------------------------------------------------------------------------
# #1253 TODO stale-close previews, namespace matching, reminder completion
# ---------------------------------------------------------------------------


@pytest.mark.online
def test_todo_stale_preview_write_and_reminder_parity(matrix_store: Any) -> None:
    backend = build_graph_backend(matrix_store)
    todos = backend.todos()
    store = matrix_store
    eight_days_ago = datetime.now(UTC) - timedelta(days=8)

    stale = todos.create_todo(content="stale ns1", namespace="ns1", due_date="2027-01-01")
    fresh = todos.create_todo(content="fresh ns1", namespace="ns1", due_date="2027-01-01")
    foreign = todos.create_todo(content="stale ns2", namespace="ns2")
    store.execute(
        "MATCH (n:Todo {uuid: $uuid}) SET n.created_at = $ts",
        {"uuid": stale["uuid"], "ts": _instant(store, eight_days_ago)},
    )
    store.execute(
        "MATCH (n:Todo {uuid: $uuid}) SET n.created_at = $ts",
        {"uuid": foreign["uuid"], "ts": _instant(store, eight_days_ago)},
    )

    def todo_status(uuid: str) -> str:
        return _one(store, "MATCH (n:Todo {uuid: $u}) RETURN n.status AS s", {"u": uuid})["s"]

    def reminder_status(uuid: str) -> str:
        return _one(
            store,
            "MATCH (t:Todo {uuid: $u})-[:HAS_REMINDER]->(r:Entity) RETURN r.status AS s",
            {"u": uuid},
        )["s"]

    # Repository dry run with a custom threshold: preview only, no mutation.
    preview = todos.close_stale_todos(older_than_days=5, dry_run=True, namespace="ns1")
    assert preview["dry_run"] is True
    assert preview["closed_count"] == 0
    assert preview["preview_count"] == 1
    assert preview["preview"] == [stale["uuid"]]
    assert preview["older_than_days"] == 5
    assert todo_status(stale["uuid"]) == "open"
    assert reminder_status(stale["uuid"]) == "open"

    # Non-matching namespace previews nothing.
    assert todos.close_stale_todos(older_than_days=5, dry_run=True, namespace="ns1")[
        "preview_count"
    ] == 1
    assert todos.close_stale_todos(older_than_days=5, dry_run=True, namespace="ns-none")[
        "preview_count"
    ] == 0

    # Write: reported counts match committed state; reminder completes with the todo;
    # the other silo's stale todo and the fresh todo are untouched.
    result = todos.close_stale_todos(older_than_days=5, dry_run=False, namespace="ns1")
    assert result["closed_count"] == 1
    assert result["preview_count"] == 1
    assert todo_status(stale["uuid"]) == "closed"
    assert reminder_status(stale["uuid"]) == "completed"
    assert todo_status(fresh["uuid"]) == "open"
    assert todo_status(foreign["uuid"]) == "open"

    # Single close completes its reminder in the same step, exactly once.
    assert todos.close_todo(fresh["uuid"]) is True
    assert reminder_status(fresh["uuid"]) == "completed"
    assert todos.close_todo(fresh["uuid"]) is False


@pytest.mark.online
def test_stale_todo_write_rechecks_silo_for_shared_uuid(matrix_store: Any) -> None:
    """An imported UUID can occur in two silos. Neither TODO has a reminder."""
    todos = build_graph_backend(matrix_store).todos()
    created = _instant(matrix_store, datetime.now(UTC) - timedelta(days=8))
    for silo in ("east", "west"):
        matrix_store.execute(
            "CREATE (:Todo {uuid:'shared-id', status:'open', content:'old', "
            "namespace:$ns, created_at:$created})",
            {"ns": silo, "created": created},
        )

    result = todos.close_stale_todos(older_than_days=5, dry_run=False, namespace="east")
    assert result["preview"] == ["shared-id"]
    assert result["closed_count"] == 1
    assert matrix_store.execute(
        "MATCH (t:Todo {uuid:'shared-id'}) RETURN t.namespace AS silo, t.status AS status ORDER BY silo"
    ) == [{"silo": "east", "status": "closed"}, {"silo": "west", "status": "open"}]


def _todo_client(store: Any, tool: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from archolith_mcp_framework import create_gateway_server
    from fastmcp import Client

    from menhir.core.backend_runtime import RuntimeProvider
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

    runtime = RuntimeProvider(SimpleNamespace(graph_adapter=MemoryGraphAdapter(store)), process_session=None)
    monkeypatch.setattr(tool, "get_backend", lambda: runtime)
    server = create_gateway_server("todo-parity", always_visible=[tool.name])
    tool.register(server)
    return Client(server)


@pytest.mark.online
@pytest.mark.asyncio
async def test_shared_todo_inbound_scope(matrix_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A shared target does not make its source memories public (#1379, #1294)."""
    from menhir.mcp.tools.ops.get_todo import GetTodoTool

    todos = build_graph_backend(matrix_store).todos()
    uuid = todos.create_todo(content="shared task", namespace="default")["uuid"]
    for key, ns, group in (
        ("a", "alpha", "alpha"), ("b", "beta", "beta"), ("shared", "default", ""),
        ("legacy", None, ""), ("foreign", None, "beta"), ("unknown", None, None),
    ):
        matrix_store.execute(
            "CREATE (:Entity {uuid:$id, name:$name, scope:'PERSISTENT', namespace:$ns, group_id:$group})",
            {"id": key, "name": f"source-{key}", "ns": ns, "group": group},
        )
        assert todos.link_memory_to_todo(key, uuid, "mentions")["linked"]
    for relation in ("blocks", "informs", "related"):
        assert todos.link_memory_to_todo("a", uuid, relation)["reason"] == "unsupported_relation"

    def sources(namespace: str | None) -> dict[str, str]:
        row = todos.get_todo(uuid, namespace=namespace)
        assert row
        return {link["memory_uuid"]: link["memory_name"] for link in row["inbound_links"]}

    shared = {"shared": "source-shared", "legacy": "source-legacy"}
    assert sources("default") == shared
    assert sources("alpha") == {**shared, "a": "source-a"}
    assert sources("beta") == {**shared, "b": "source-b", "foreign": "source-foreign"}
    assert set(sources(None)) == {"a", "b", "shared", "legacy", "foreign", "unknown"}
    assert todos.todo_inbound_links(uuid, namespaces=[]) == []

    async with _todo_client(matrix_store, GetTodoTool(), monkeypatch) as client:
        result = await client.call_tool("get_todo", {"uuid": uuid, "namespace": "alpha"})
        assert not result.is_error
        text = result.content[0].text
        assert "mentions_todo: source-a" in text and "source-shared" in text
        assert all(name not in text for name in ("source-b", "source-foreign", "source-unknown"))

    # A second TODO can share the UUID. Its links must not join into the visible one.
    matrix_store.execute(
        "CREATE (:Entity {uuid:'other', name:'other', namespace:'alpha'})"
        "-[:ADDRESSES_TODO]->(:Todo {uuid:$uuid, namespace:'beta'})", {"uuid": uuid},
    )
    assert sources("alpha") == {**shared, "a": "source-a"}
    if isinstance(matrix_store, FalkorLiteRepository):
        matrix_store.execute(
            "MATCH (t:Todo {uuid:$uuid, namespace:'default'}) "
            "CREATE (:Entity {uuid:'old', name:'prior', namespace:'beta'})-[:BLOCKS_TODO]->(t)",
            {"uuid": uuid},
        )
        assert "old" not in sources("alpha")
        links = todos.todo_inbound_links(uuid, namespaces=["beta", "default"])
        assert any(link["memory_uuid"] == "old" and link["memory_name"] == "prior" for link in links)


@pytest.mark.online
@pytest.mark.parametrize("content", ["", "   ", "\t\n"])
def test_blank_todo_is_refused(matrix_store: Any, content: str) -> None:
    """Neither engine saves a todo with no text (#1517)."""
    todos = build_graph_backend(matrix_store).todos()

    with pytest.raises(ValueError, match="non-empty"):
        todos.create_todo(content=content, namespace="ns1", due_date="2028-01-01")

    assert _one(matrix_store, "MATCH (t:Todo) RETURN count(t) AS n")["n"] == 0
    assert _one(matrix_store, "MATCH (r:Entity) RETURN count(r) AS n")["n"] == 0


@pytest.mark.online
def test_todo_text_is_saved_without_surrounding_spaces(matrix_store: Any) -> None:
    todos = build_graph_backend(matrix_store).todos()

    created = todos.create_todo(content="  trim me \n", namespace="ns1")

    row = _one(matrix_store, "MATCH (t:Todo {uuid:$u}) RETURN t.content AS c", {"u": created["uuid"]})
    assert created["content"] == row["c"] == "trim me"


@pytest.mark.online
@pytest.mark.parametrize(
    ("todo_ns", "episode_ns", "episode_group", "linked"),
    [
        ("alpha", "alpha", "alpha", True),
        ("alpha", "beta", "beta", False),
        ("alpha", None, "beta", False),
        ("alpha", "default", "", False),
        ("default", "default", "", True),
        ("default", None, "", True),
        ("default", "beta", "beta", False),
    ],
)
def test_todo_links_only_a_source_in_its_own_namespace(
    matrix_store: Any,
    todo_ns: str,
    episode_ns: str | None,
    episode_group: str,
    linked: bool,
) -> None:
    """A todo is never tied to another namespace's memory, and the result says so (#1518, #1519)."""
    matrix_store.execute(
        "CREATE (:Episodic {uuid:'ep', name:'source', namespace:$ns, group_id:$group})",
        {"ns": episode_ns, "group": episode_group},
    )
    todos = build_graph_backend(matrix_store).todos()

    created = todos.create_todo(content="follow up", namespace=todo_ns, episode_uuid="ep")

    row = _one(
        matrix_store,
        "MATCH (t:Todo {uuid:$u}) OPTIONAL MATCH (t)-[r:CREATED_FROM]->(:Episodic) RETURN count(r) AS n",
        {"u": created["uuid"]},
    )
    assert row["n"] == (1 if linked else 0)
    assert created["episode_linked"] is linked


@pytest.mark.online
def test_todo_with_an_unknown_source_is_saved_unlinked(matrix_store: Any) -> None:
    todos = build_graph_backend(matrix_store).todos()

    created = todos.create_todo(content="follow up", namespace="alpha", episode_uuid="missing")

    assert created["episode_linked"] is False
    assert todos.get_todo(created["uuid"], namespace="alpha")


@pytest.mark.online
def test_todo_search_skips_the_same_common_words(matrix_store: Any) -> None:
    """One word list decides what a keyword search matches on either engine (#1518)."""
    todos = build_graph_backend(matrix_store).todos()
    for content in ("above the fold", "needs a rebase", "because of drift", "first login page"):
        todos.create_todo(content=content, namespace="alpha")

    def found(query: str) -> set[str]:
        return {row["content"] for row in todos.search_by_query(query, limit=10, namespace="alpha")}

    assert found("above everything") == set()
    assert found("needs attention") == set()
    assert found("because reasons") == {"because of drift"}
    assert found("first impression") == {"first login page"}


@pytest.mark.online
def test_blank_todo_search_returns_every_open_todo_in_scope(matrix_store: Any) -> None:
    """Pins what an empty query does today, which the engines already share (#1518)."""
    todos = build_graph_backend(matrix_store).todos()
    for content, silo in (("one", "alpha"), ("two", "default"), ("three", "beta")):
        todos.create_todo(content=content, namespace=silo)
    done = todos.create_todo(content="four", namespace="alpha")
    assert todos.close_todo(done["uuid"]) is True

    rows = todos.search_by_query("", limit=10, namespace="alpha")

    assert {row["content"] for row in rows} == {"one", "two"}


@pytest.mark.online
@pytest.mark.asyncio
async def test_stale_todo_mcp_counts_and_reminders(matrix_store: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the registered tool through a real client, including its rendered counts (#1227)."""
    from menhir.mcp.tools.ops.close_stale_todos import CloseStaleTodosTool

    store = matrix_store
    todos = build_graph_backend(store).todos()
    tool = CloseStaleTodosTool()

    def seed(name: str, silo: str, days: int) -> str:
        uuid = todos.create_todo(content=name, namespace=silo, due_date="2028-01-01")["uuid"]
        store.execute(
            "MATCH (t:Todo {uuid:$u}) SET t.created_at = $ts",
            {"u": uuid, "ts": _instant(store, datetime.now(UTC) - timedelta(days=days))},
        )
        return uuid

    stale = seed("stale", "east", 8)
    fresh = seed("fresh", "east", 2)
    foreign = seed("foreign", "west", 8)
    # A reminder join can return multiple rows for one closed TODO.
    store.execute(
        "MATCH (t:Todo {uuid:$u}) CREATE (t)-[:HAS_REMINDER]->(:Entity "
        "{uuid:'extra-reminder', type:'TEMPORAL', status:'open', namespace:'east', group_id:'east'})",
        {"u": stale},
    )

    def snapshot() -> list[dict[str, Any]]:
        return [dict(row) for row in store.execute(
            "MATCH (t:Todo)-[:HAS_REMINDER]->(r:Entity) WHERE t.uuid IN $ids "
            "RETURN t.uuid AS todo, t.status AS status, t.closed_at AS closed_at, "
            "r.uuid AS reminder, r.status AS state, r.last_accessed AS accessed "
            "ORDER BY todo, reminder",
            {"ids": [stale, fresh, foreign]},
        )]

    before = snapshot()
    assert sorted(r["todo"] for r in before) == sorted([stale, stale, fresh, foreign])
    assert all(r["status"] == r["state"] == "open" for r in before)

    async with _todo_client(store, tool, monkeypatch) as client:
        async def call(namespace: str, dry_run: bool) -> list[str]:
            response = await client.call_tool(
                tool.name, {"older_than_days": 5, "dry_run": dry_run, "namespace": namespace},
            )
            assert not response.is_error
            return response.content[0].text.splitlines()

        assert await call("missing", True) == ["[DRY RUN] Stale todos older than 5 days:", "  Would close: 0"]
        assert await call("missing", False) == ["Closed 0 stale todos (older than 5 days)"]
        assert snapshot() == before
        assert await call("east", True) == [
            "[DRY RUN] Stale todos older than 5 days:", "  Would close: 1", "  UUIDs:", f"    - {stale}",
        ]
        assert snapshot() == before
        assert await call("east", False) == [
            "Closed 1 stale todos (older than 5 days)", "  UUIDs:", f"    - {stale}",
        ]
        after = snapshot()
        assert [(r["todo"], r["reminder"]) for r in after] == [(r["todo"], r["reminder"]) for r in before]
        for old, new in zip(before, after, strict=True):
            if old["todo"] == stale:
                assert new["status"] == "closed" and new["closed_at"]
                assert new["state"] == "completed" and new["accessed"]
            else:
                assert new == old
        assert await call("east", False) == ["Closed 0 stale todos (older than 5 days)"]
        assert snapshot() == after


# ---------------------------------------------------------------------------
# #1251 Candidate scrubbing/normalization + promotion
# ---------------------------------------------------------------------------


@pytest.mark.online
def test_candidate_scrubbing_and_promotion_parity(matrix_store: Any) -> None:
    backend = build_graph_backend(matrix_store)
    candidates = backend.candidates()

    created = candidates.create_candidate(
        content=f"friction {AWS} observed",
        source="painscan",
        cluster_id="parity-c1",
        label=f"leak {GITHUB} " + "x" * 200,
        notes=[f"note {AWS}"] + ["n" * 400] * 20,
        namespace="ns1",
    )
    uuid = created["uuid"]

    fetched = candidates.fetch_candidate(uuid, namespace="ns1")
    assert fetched is not None
    assert AWS not in fetched["content"] and "[REDACTED:" in fetched["content"]
    assert GITHUB not in fetched["label"] and "[REDACTED:" in fetched["label"]
    assert fetched["name"] == fetched["label"][:120]
    assert len(fetched["notes"]) == 12
    assert all(len(note) <= 280 for note in fetched["notes"])
    assert all(AWS not in note for note in fetched["notes"])

    # Wrong silo cannot promote; right silo promotes exactly once.
    assert candidates.promote_candidate(uuid, namespace="ns2") is False
    assert candidates.fetch_candidate(uuid, namespace="ns1") is not None
    assert candidates.promote_candidate(uuid, namespace="ns1") is True
    assert candidates.promote_candidate(uuid, namespace="ns1") is False
    assert candidates.fetch_candidate(uuid, namespace="ns1") is None


# ---------------------------------------------------------------------------
# #1252 Verifier bindings, namespace fences, evidence, legacy adoption
# ---------------------------------------------------------------------------


@pytest.mark.online
def test_verifier_lifecycle_evidence_and_legacy_adoption_parity(matrix_store: Any) -> None:
    backend = build_graph_backend(matrix_store)
    verifiers = backend.verifiers()
    store = matrix_store
    at = "2026-12-12T00:00:00+00:00"

    store.execute(
        "CREATE (:Entity {uuid: 'reg-1', name: 'count', view_kind: 'counter',"
        " namespace: 'ns1', group_id: 'ns1'})"
    )
    store.execute(
        "CREATE (:Entity {uuid: 'belief-1', name: 'belief', namespace: 'ns1', group_id: 'ns1'})"
    )
    store.execute(
        "CREATE (:Entity {uuid: 'foreign-1', name: 'foreign', namespace: 'ns2', group_id: 'ns2'})"
    )

    vid = verifiers.upsert_verifier(
        kind="shell",
        params={"cmd": "echo 1"},
        register_subject="proj",
        register_counter="tests",
        namespace="ns1",
    )
    assert vid and "-" in vid  # canonical dashed uuid on both engines
    assert (
        verifiers.upsert_verifier(
            kind="shell",
            params={"cmd": "echo 1"},
            register_subject="proj",
            register_counter="tests",
            namespace="ns1",
        )
        == vid
    )

    foreign_vid = verifiers.upsert_verifier(
        kind="shell",
        params={"cmd": "echo 1"},
        register_subject="proj",
        register_counter="tests",
        namespace="ns2",
    )
    assert foreign_vid != vid

    # Namespace fences: cross-silo link/edge writes are refused.
    assert verifiers.link_reference(belief_uuid="belief-1", register_uuid="reg-1") is True
    assert verifiers.link_reference(belief_uuid="foreign-1", register_uuid="reg-1") is False
    assert verifiers.ensure_verified_edge(register_uuid="reg-1", verifier_uuid=vid) is True
    assert verifiers.ensure_verified_edge(register_uuid="reg-1", verifier_uuid=foreign_vid) is False

    verifiers.stamp_probe(verifier_uuid=vid, status="pending", at=at)
    verifiers.stamp_verifier(verifier_uuid=vid, value=42.0, display="42", at=at)
    props = _one(
        store,
        "MATCH (v {uuid: $u}) RETURN v.last_probe_status AS s, v.last_value AS val",
        {"u": vid},
    )
    assert props["s"] == "refreshed"
    assert float(props["val"]) == 42.0

    assert (
        verifiers.flag_referencing_beliefs(
            verifier_uuid=vid, new_value=43.0, display="43", at=at
        )
        == 1
    )
    belief = _one(
        store,
        "MATCH (b:Entity {uuid: $u}) RETURN b.needs_review AS nr",
        {"u": "belief-1"},
    )
    assert belief["nr"] is True

    # Recall compatibility: the shared evidence query reads the canonical shape.
    rows = {r["uuid"]: r for r in backend.fetch_candidate_metadata(["belief-1", "foreign-1"])}
    evidence = rows["belief-1"]["verifier_evidence"]
    assert len(evidence) == 1
    assert evidence[0]["verifier_uuid"] == vid
    assert float(evidence[0]["value"]) == 42.0
    assert evidence[0]["last_probe_status"] == "refreshed"
    assert rows["foreign-1"]["verifier_evidence"] == []

    # Legacy adoption: a pre-canonical node for the same binding keeps its uuid
    # and observations instead of being duplicated by the canonical MERGE. Adoption
    # stays inside one silo: the unstamped Neo4j legacy node belongs to the default
    # silo and is adopted by a default-silo upsert; the Falkor legacy node is ns1.
    legacy_key = verifier_key_for("env_key", {"key": "K"}, "legacyproj", "enabled")
    legacy_sha = legacy_verifier_key_for("ns1", "env_key", {"key": "K"}, "legacyproj", "enabled")
    if isinstance(store, FalkorLiteRepository):
        legacy_ns = "ns1"
        store.execute(
            "CREATE (:Verifier {uuid: 'legacy-uuid', verifier_key: $sha, kind: 'env_key',"
            " params_json: $pj, register_subject: 'legacyproj', register_counter: 'enabled',"
            " namespace: 'ns1', last_value: 41.0, last_probe_status: 'refreshed'})",
            {"sha": legacy_sha, "pj": '{"key":"K"}'},
        )
    else:
        legacy_ns = "default"
        store.execute(
            "CREATE (:Entity {uuid: 'legacy-uuid', is_verifier: true, verifier_key: $key,"
            " verifier_kind: 'env_key', verifier_params: $pj,"
            " register_subject: 'legacyproj', register_counter: 'enabled',"
            " namespace: '', last_value: 41.0, last_probe_status: 'refreshed'})",
            {"key": legacy_key, "pj": '{"key": "K"}'},
        )
    adopted = verifiers.upsert_verifier(
        kind="env_key",
        params={"key": "K"},
        register_subject="legacyproj",
        register_counter="enabled",
        namespace=legacy_ns,
    )
    assert adopted == "legacy-uuid"
    adopted_props = _one(
        store,
        "MATCH (v {uuid: $u}) RETURN v.last_value AS val, v.verifier_kind AS kind,"
        " v.namespace AS ns",
        {"u": adopted},
    )
    assert float(adopted_props["val"]) == 41.0
    assert adopted_props["kind"] == "env_key"
    assert adopted_props["ns"] == legacy_ns


@pytest.mark.online
def test_verifier_adoption_guards_parity(matrix_store: Any) -> None:
    """#1252 review scenarios, durable-state checked on both engines."""
    backend = build_graph_backend(matrix_store)
    verifiers = backend.verifiers()
    store = matrix_store
    falkor = isinstance(store, FalkorLiteRepository)

    def seed_legacy(uuid: str, subject: str, params: dict[str, Any], last_value: float,
                    *, label: str = "legacy", namespace: str = "ns1") -> None:
        if falkor:
            label_sql = ":Episodic" if label == "wrong" else ":Verifier"
            store.execute(
                f"CREATE ({label_sql} {{uuid: $u, verifier_key: $k, kind: 'shell',"
                " params_json: $pj, register_subject: $s, register_counter: 'tests',"
                " namespace: $ns, last_value: $lv})",
                {
                    "u": uuid,
                    "k": legacy_verifier_key_for(namespace, "shell", params, subject, "tests"),
                    "pj": '{"cmd":"' + params["cmd"] + '"}',
                    "s": subject,
                    "ns": namespace,
                    "lv": last_value,
                },
            )
        elif label == "wrong":
            store.execute(
                "CREATE (:Episodic {uuid: $u, verifier_key: $k, verifier_kind: 'shell',"
                " verifier_params: $pj, register_subject: $s, register_counter: 'tests',"
                " namespace: $ns, last_value: $lv})",
                {
                    "u": uuid,
                    "k": verifier_key_for("shell", params, subject, "tests"),
                    "pj": '{"cmd": "' + params["cmd"] + '"}',
                    "s": subject,
                    "ns": namespace,
                    "lv": last_value,
                },
            )
        else:
            store.execute(
                "CREATE (:Entity {uuid: $u, verifier_key: $k, verifier_kind: 'shell',"
                " verifier_params: $pj, register_subject: $s, register_counter: 'tests',"
                " namespace: $ns, last_value: $lv})",
                {
                    "u": uuid,
                    "k": verifier_key_for("shell", params, subject, "tests"),
                    "pj": '{"cmd": "' + params["cmd"] + '"}',
                    "s": subject,
                    "ns": namespace,
                    "lv": last_value,
                },
            )

    def node(uuid: str) -> dict[str, Any]:
        return _one(
            store,
            "MATCH (v {uuid: $u}) RETURN v.last_value AS lv, v.verifier_key AS k",
            {"u": uuid},
        )

    # Two old bindings, identical kind/subject/counter, different params: upserting
    # B adopts B only; A, its last result, and its register link stay intact.
    for suffix in ("a", "b"):
        store.execute(
            "CREATE (:Entity {uuid: $u, namespace: 'ns1'})",
            {"u": f"reg-{suffix}"},
        )
    seed_legacy("a-uuid", "proj", {"cmd": "echo A"}, 1.0)
    seed_legacy("b-uuid", "proj", {"cmd": "echo B"}, 2.0)
    store.execute(
        "MATCH (r:Entity {uuid: 'reg-a'}), (v {uuid: 'a-uuid'}) CREATE (r)-[:VERIFIED_BY]->(v)"
    )
    store.execute(
        "MATCH (r:Entity {uuid: 'reg-b'}), (v {uuid: 'b-uuid'}) CREATE (r)-[:VERIFIED_BY]->(v)"
    )

    adopted_b = verifiers.upsert_verifier(
        kind="shell", params={"cmd": "echo B"}, register_subject="proj",
        register_counter="tests", namespace="ns1",
    )
    assert adopted_b == "b-uuid"
    assert float(node("a-uuid")["lv"]) == 1.0
    a_edges = store.execute(
        "MATCH (r:Entity {uuid: 'reg-a'})-[:VERIFIED_BY]->(v {uuid: 'a-uuid'}) RETURN count(v) AS c"
    )
    assert int(a_edges[0]["c"]) == 1
    b_edges = store.execute(
        "MATCH (r:Entity {uuid: 'reg-b'})-[:VERIFIED_BY]->(v {uuid: 'b-uuid'}) RETURN count(v) AS c"
    )
    assert int(b_edges[0]["c"]) == 1

    # Repeat upsert (fresh accessor, i.e. restart discovery) returns the same node.
    fresh = build_graph_backend(store).verifiers()
    assert fresh.upsert_verifier(
        kind="shell", params={"cmd": "echo B"}, register_subject="proj",
        register_counter="tests", namespace="ns1",
    ) == "b-uuid"

    # Ambiguous duplicates refuse before mutation: both legacy nodes survive.
    seed_legacy("dup-1", "dup", {"cmd": "echo C"}, 3.0)
    seed_legacy("dup-2", "dup", {"cmd": "echo C"}, 4.0)
    with pytest.raises(ValueError, match="ambiguous legacy verifier bindings"):
        verifiers.upsert_verifier(
            kind="shell", params={"cmd": "echo C"}, register_subject="dup",
            register_counter="tests", namespace="ns1",
        )
    assert float(node("dup-1")["lv"]) == 3.0
    assert float(node("dup-2")["lv"]) == 4.0

    # Wrong label is never adopted; a fresh canonical node is created instead.
    seed_legacy("wrong-1", "wrongproj", {"cmd": "echo D"}, 5.0, label="wrong")
    created = verifiers.upsert_verifier(
        kind="shell", params={"cmd": "echo D"}, register_subject="wrongproj",
        register_counter="tests", namespace="ns1",
    )
    assert created != "wrong-1"
    assert float(node("wrong-1")["lv"]) == 5.0

    # Unstamped (default-silo) legacy node: a named-silo upsert must not adopt it;
    # a default-silo upsert does.
    if falkor:
        store.execute(
            "CREATE (:Entity {uuid: 'e-uuid', is_verifier: true, verifier_key: $k,"
            " verifier_kind: 'shell', verifier_params: $pj, register_subject: 'eproj',"
            " register_counter: 'tests', namespace: '', last_value: 6.0})",
            {
                "k": verifier_key_for("shell", {"cmd": "echo E"}, "eproj", "tests"),
                "pj": '{"cmd": "echo E"}',
            },
        )
    else:
        seed_legacy("e-uuid", "eproj", {"cmd": "echo E"}, 6.0, namespace="")
    named = verifiers.upsert_verifier(
        kind="shell", params={"cmd": "echo E"}, register_subject="eproj",
        register_counter="tests", namespace="ns1",
    )
    assert named != "e-uuid"
    assert float(node("e-uuid")["lv"]) == 6.0
    defaulted = verifiers.upsert_verifier(
        kind="shell", params={"cmd": "echo E"}, register_subject="eproj",
        register_counter="tests", namespace="default",
    )
    assert defaulted == "e-uuid"
    assert float(node("e-uuid")["lv"]) == 6.0


# ---------------------------------------------------------------------------
# #1254 View repair receipts, fencing, changed-identity completion guard
# ---------------------------------------------------------------------------


@pytest.mark.online
def test_view_projection_repair_receipt_parity(matrix_store: Any) -> None:
    backend = build_graph_backend(matrix_store)
    repairs = backend.view_projection_repairs()
    target = {"kind": "scalar_state", "namespace": "ns1", "subject_uuid": "subj-1"}

    with pytest.raises(ValueError, match="operation_id must be non-blank"):
        repairs.produce_scalar_rebuild_receipts(operation_id="", targets=[target])

    # Live current Views matching the receipts' synthetic keys and claimed identity.
    for subject in ("subj-1", "subj-2"):
        matrix_store.execute(
            "CREATE (:Entity {uuid: $u, view_key: $vk, view_current: true,"
            " view_kind: 'scalar_state', view_subtype: '', namespace: 'ns1',"
            " view_subject_uuid: $subject, view_predicate: '', view_domain: ''})",
            {"u": f"view-{subject}", "vk": f"ingest-apply:scalar_state:{subject}", "subject": subject},
        )

    target2 = {"kind": "scalar_state", "namespace": "ns1", "subject_uuid": "subj-2"}
    assert repairs.produce_scalar_rebuild_receipts(
        operation_id="op-1", targets=[target, target2]
    ) == 2
    assert repairs.produce_scalar_rebuild_receipts(operation_id="op-1", targets=[target]) == 0
    assert repairs.receipt_status_counts("op-1") == {"pending": 2}

    # Operation-scoped receipts are invisible to unscoped claims.
    assert repairs.claim_pending(owner_id="worker-1") == []

    claims = repairs.claim_pending(owner_id="worker-1", operation_id="op-1", limit=10)
    assert len(claims) == 2
    claim = next(c for c in claims if c.repair_key == scalar_rebuild_repair_key("op-1", target))
    claim2 = next(c for c in claims if c.repair_key == scalar_rebuild_repair_key("op-1", target2))
    assert claim.view_key == "ingest-apply:scalar_state:subj-1"

    # Change the LIVE View after claiming (receipt and claim untouched): completion
    # of that claim must be refused as stale, while the unchanged control completes.
    matrix_store.execute(
        "MATCH (v:Entity {uuid: 'view-subj-1'}) SET v.view_subject_uuid = 'someone-else'"
    )
    assert repairs.complete(claim) is False
    receipt = _one(
        matrix_store,
        "MATCH (r:ViewProjectionRepair {repair_key: $k})"
        " RETURN r.view_key AS vk, r.status AS s, r.claim_token AS tok",
        {"k": claim.repair_key},
    )
    assert receipt["vk"] == "ingest-apply:scalar_state:subj-1"
    assert receipt["s"] == "claimed"
    assert receipt["tok"] == claim.claim_token

    assert repairs.complete(claim2) is True
    assert repairs.receipt_status_counts("op-1") == {"claimed": 1, "complete": 1}


@pytest.mark.online
def test_repair_service_missing_operation_releases_batch_parity(matrix_store: Any) -> None:
    from menhir.infrastructure.graph_backend import GraphOperationNotImplemented
    from menhir.services.view_projection_repair import ViewProjectionRepairService

    class _GoniRebuilder:
        def rebuild_scalar_state(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            raise GraphOperationNotImplemented("parity", "rebuild_scalar_state")

        def rebuild_scalar_history(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            raise GraphOperationNotImplemented("parity", "rebuild_scalar_history")

    backend = build_graph_backend(matrix_store)
    repairs = backend.view_projection_repairs()
    targets = [
        {"kind": "scalar_state", "namespace": "ns1", "subject_uuid": f"rel-{i}"} for i in (1, 2)
    ]
    assert repairs.produce_scalar_rebuild_receipts(operation_id="op-rel", targets=targets) == 2

    service = ViewProjectionRepairService(repairs, scalar_rebuilder=_GoniRebuilder())
    with pytest.raises(GraphOperationNotImplemented):
        service.run_pending(owner_id="worker-1", operation_id="op-rel")

    # Nothing failed, nothing leased: both receipts are pending again with the
    # claim-time attempt increment undone, and they reclaim immediately.
    assert repairs.receipt_status_counts("op-rel") == {"pending": 2}
    rows = matrix_store.execute(
        "MATCH (r:ViewProjectionRepair {operation_id: 'op-rel'})"
        " RETURN coalesce(r.attempt_count, 0) AS attempts,"
        " coalesce(r.failure_count, 0) AS failures, r.claim_owner AS owner"
    )
    assert rows and all(
        int(row["attempts"]) == 0 and int(row["failures"]) == 0 and not row["owner"]
        for row in rows
    )
    assert len(repairs.claim_pending(owner_id="worker-2", operation_id="op-rel")) == 2


# ---------------------------------------------------------------------------
# #1255 Orphan cleanup age floor, protected rows, journaling
# ---------------------------------------------------------------------------


@pytest.mark.online
def test_orphan_cleanup_safeguards_parity(
    matrix_store: Any, caplog: pytest.LogCaptureFixture
) -> None:
    backend = build_graph_backend(matrix_store)
    maintenance = backend.episode_maintenance()
    store = matrix_store
    old = _instant(store, datetime.now(UTC) - timedelta(days=8))
    recent = _instant(store, datetime.now(UTC) - timedelta(days=1))

    def seed(uuid: str, created: Any, **props: Any) -> None:
        params: dict[str, Any] = {
            "uuid": uuid,
            "created_at": created,
            "scope": "SESSION",
            "processing_state": "READY",
            "content": "",
            "user_flagged": False,
        }
        params.update(props)
        assignments = ", ".join(f"{k}: ${k}" for k in params)
        store.execute(f"CREATE (:Episodic {{{assignments}}})", params)

    seed("orphan-old", old)
    seed("orphan-recent", recent)
    seed("orphan-flagged", old, user_flagged=True)
    seed("orphan-text", old, content="still has text")
    seed("orphan-marked", old)
    store.execute("CREATE (:Entity {uuid: 'neighbour-1'})")
    store.execute(
        "MATCH (n:Episodic {uuid: 'orphan-text'}), (e:Entity {uuid: 'neighbour-1'})"
        " CREATE (n)-[:MENTIONS]->(e)"
    )
    # orphan-text now carries both text and a neighbour; give the marked row its marker.
    store.execute("CREATE (:ErasureMarker {subject_uuid: 'orphan-marked'})")

    def exists(uuid: str) -> bool:
        rows = store.execute(
            "MATCH (n:Episodic {uuid: $u}) RETURN count(n) AS c", {"u": uuid}
        )
        return bool(rows and int(rows[0]["c"]) > 0)

    # The seven-day floor is enforced by the backend even when asked for 0.
    with caplog.at_level(logging.INFO):
        assert maintenance.cleanup_orphan_episodes(None, dry_run=True, min_age_days=0) == 1
    for uuid in ("orphan-old", "orphan-recent", "orphan-flagged", "orphan-text", "orphan-marked"):
        assert exists(uuid), f"dry run must not delete {uuid}"

    with caplog.at_level(logging.INFO):
        assert maintenance.cleanup_orphan_episodes(None, dry_run=False, min_age_days=0) == 1
    assert not exists("orphan-old")
    for uuid in ("orphan-recent", "orphan-flagged", "orphan-text", "orphan-marked"):
        assert exists(uuid), f"protected row {uuid} must survive"
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "orphan-old" in logged  # deleted uuid journalled from the mutation


# ---------------------------------------------------------------------------
# #1256 Artifact reconciliation readiness + legacy migration, run twice
# ---------------------------------------------------------------------------


@pytest.mark.online
def test_artifact_prepare_and_resume_parity(matrix_store: Any) -> None:
    backend = build_graph_backend(matrix_store)
    artifacts = backend.work_artifacts()
    store = matrix_store

    store.execute(
        "CREATE (:ArtifactSource {locator_repository: 'menhir', medium: 'markdown',"
        " locator_path: '.agent/plans/x.md', version: $version, integrity: 'abc123'})",
        {"version": "f441a237" * 5},
    )

    preflight = artifacts.artifact_reconciliation_preflight()
    assert preflight["sources"] == 1
    assert preflight["missing_source_uuids"] == 1
    assert preflight["stale_schema_versions"] == 1
    assert preflight["missing_version_kinds"] == 1
    assert preflight["missing_integrity_algorithms"] == 1

    def source_props() -> dict[str, Any]:
        return _one(
            store,
            "MATCH (s:ArtifactSource) RETURN s.current_locator_key AS k,"
            " s.version_kind AS vk, s.integrity_algorithm AS ia,"
            " s.schema_version AS sv, s.source_uuid AS uuid",
        )

    assert artifacts.backfill_source_uuids() == 1
    assert artifacts.backfill_current_locator_keys() == 1
    schema = artifacts.activate_artifact_reconciliation_schema()
    assert schema["ready"] is True, schema
    assert schema["constraints_missing"] == []

    props = source_props()
    assert props["k"] == "menhir|markdown|.agent/plans/x.md"
    assert props["vk"] == "legacy_commit_sha"
    assert props["ia"] == "sha256"
    assert int(props["sv"]) == 2
    assert props["uuid"] and "-" in props["uuid"]

    # Resumed migration: same locator keys, still ready, nothing re-stamped.
    assert artifacts.backfill_current_locator_keys() == 0
    assert artifacts.activate_artifact_reconciliation_schema()["ready"] is True
    assert source_props() == props
    after = artifacts.artifact_reconciliation_preflight()
    assert after["missing_source_uuids"] == 0
    assert after["missing_locator_keys"] == 0
    assert after["stale_schema_versions"] == 0
    assert after["missing_version_kinds"] == 0
    assert after["missing_integrity_algorithms"] == 0


@pytest.mark.online
@pytest.mark.asyncio
async def test_artifact_review_persists_only_evidence_backed_promotion(
    matrix_store: Any,
) -> None:
    from uuid import uuid4

    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
    from menhir.services.artifact_service import ArtifactService

    backend = build_graph_backend(matrix_store)
    service = ArtifactService(MemoryGraphAdapter(backend))
    for kind, promoted in (("agent_inference", False), ("git", True)):
        key = str(uuid4())
        result = await service.capture(
            artifact_id=key,
            artifact_type="decision",
            summary="Review fixture",
            source="llm",
            evidence=[{"kind": kind, "ref": "example"}],
        )
        assert result["status"] == "candidate"
        review = await service.promote(key)
        assert review["status"] == ("trusted" if promoted else "refused")
        if not promoted:
            assert review["reason"] == "no_promotable_evidence"
            assert not backend.artifacts().promote_artifact(key)
        row = _one(
            matrix_store,
            "MATCH (a:Entity {artifact_id: $key}) RETURN a.artifact_status AS status, "
            "a.source_confidence AS confidence, a.scope AS scope",
            {"key": key},
        )
        assert row == {
            "status": "trusted" if promoted else "candidate",
            "confidence": pytest.approx(0.9 if promoted else 0.4),
            "scope": "PERSISTENT" if promoted else "CANDIDATE",
        }
