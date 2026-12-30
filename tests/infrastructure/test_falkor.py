"""Contracts for the internal native Falkor repository and shared runtime seam."""

import sqlite3
import sys
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace

import pytest

from menhir.infrastructure.falkor import (
    FalkorLiteRepository,
    decode_instant,
    encode_instant,
)
from menhir.infrastructure.neo4j import SagaOwnershipRevoked, revocation_scope


def test_native_repair_keys_preserve_namespace_kind_operation_and_subject():
    from menhir.infrastructure.falkor import repair_key

    namespaces = [None, "", "default", "N", "Vdefault", "雪", "\\u0000null", "a\x1fb"]
    keys = {repair_key("op", "MEMORY_DELETE", ns, "subject") for ns in namespaces}
    assert len(keys) == len(namespaces)
    assert all(key.startswith("fn1:") and "\x00" not in key for key in keys)
    baseline = repair_key("op", "MEMORY_DELETE", None, "subject")
    assert baseline != repair_key("other", "MEMORY_DELETE", None, "subject")
    assert baseline != repair_key("op", "NAMESPACE_DELETE", None, "subject")
    assert baseline != repair_key("op", "MEMORY_DELETE", None, "other")


def test_neo4j_reconcile_identity_remains_unchanged():
    from menhir.infrastructure.typed_assertion_repository import TypedAssertionRepository

    repo = TypedAssertionRepository(SimpleNamespace())
    assert repo._receipt_key(" op ", "ENTITY_UNMERGE", None) == "op\x1fENTITY_UNMERGE\x1f\x00null"
    assert repo._receipt_key("op", "ENTITY_MERGE", "default") == "op\x1fENTITY_MERGE\x1fdefault"


@pytest.mark.parametrize(
    "value",
    [
        "2026-11-05T00:00:00Z",
        "2026-11-05T02:00:00+02:00",
        datetime(2026, 11, 4, 19, tzinfo=timezone(timedelta(hours=-5))),
        datetime(2026, 11, 5),
    ],
)
def test_instant_representation_matches_graphiti(value):
    from graphiti_core.utils.datetime_utils import convert_datetimes_to_strings

    expected = convert_datetimes_to_strings(datetime(2026, 11, 5, tzinfo=UTC))
    assert encode_instant(value) == expected
    assert decode_instant(encode_instant(value)) == datetime(2026, 11, 5, tzinfo=UTC)


def test_canonical_instant_string_order_matches_time_order():
    instants = [datetime(2026, 11, 5, tzinfo=UTC) + timedelta(microseconds=i) for i in [1_000_000, 999999, 1, 0]]
    assert sorted(map(encode_instant, instants)) == list(map(encode_instant, sorted(instants)))


def test_dst_fold_preserves_distinct_instants():
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        zone = ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        pytest.skip("IANA timezone database is not installed on this host")
    first = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=0)
    second = first.replace(fold=1)
    assert decode_instant(encode_instant(second)) - decode_instant(encode_instant(first)) == timedelta(hours=1)
    assert encode_instant(first) < encode_instant(second)


@pytest.mark.parametrize("value", ["invalid", "2026-11-05T00:00:00.123456789Z", 42, None])
def test_instant_refuses_invalid_or_lossy_input(value):
    with pytest.raises((TypeError, ValueError)):
        encode_instant(value)


def test_dispatch_preserves_budget_ownership_and_ambiguous_failure(tmp_path):
    calls = []

    def query(text, params, *, timeout):
        calls.append((text, params, timeout))
        if text == "ambiguous":
            raise ConnectionError("lost acknowledgement")
        return SimpleNamespace(header=[(1, "value")], result_set=[[params["instant"]]])

    repo = FalkorLiteRepository(tmp_path / "graph.rdb")
    repo._db = SimpleNamespace(select_graph=lambda _name: SimpleNamespace(query=query))
    instant = datetime(2026, 11, 5, tzinfo=UTC)
    assert repo.execute("RETURN $instant AS value", {"instant": instant}, timeout_s=0.0011) == [
        {"value": encode_instant(instant)}
    ]
    assert calls[-1][2] == 2
    with revocation_scope(lambda: False), pytest.raises(SagaOwnershipRevoked):
        repo.execute("forbidden")
    assert len(calls) == 1
    with pytest.raises(ConnectionError):
        repo.execute("ambiguous", safe_to_reexecute=True)
    assert len(calls) == 2, "ambiguous mutation was retried"
    with pytest.raises(NotImplementedError):
        repo.execute_write(lambda _: pytest.fail("unsupported callback must not run"))


@pytest.mark.parametrize("timeout", [0, -1, True, float("nan"), float("inf")])
def test_invalid_budget_refused_before_server_start(tmp_path, timeout):
    repo = FalkorLiteRepository(tmp_path / "graph.rdb")
    with pytest.raises(ValueError):
        repo.execute("RETURN 1", timeout_s=timeout)
    assert repo._db is None


def test_close_persists_once_and_cannot_reopen(tmp_path):
    calls = []
    repo = FalkorLiteRepository(tmp_path / "graph.rdb")
    repo._db = SimpleNamespace(
        client=SimpleNamespace(save=lambda: calls.append("save")), close=lambda: calls.append("close")
    )
    repo.close()
    repo.close()
    assert calls == ["save", "close"]
    with pytest.raises(RuntimeError, match="closed"):
        repo.execute("RETURN 1")


def test_failed_persistence_keeps_owner_available_for_recovery(tmp_path):
    calls = []

    def save():
        raise OSError("disk full")

    repo = FalkorLiteRepository(tmp_path / "graph.rdb")
    repo._db = SimpleNamespace(client=SimpleNamespace(save=save), close=lambda: calls.append("close"))
    with pytest.raises(OSError, match="disk full"):
        repo.close()
    assert not repo._closed and calls == []


def _closing_db(calls, *, save_fails=False, disconnect_fails=False):
    """A fake db that records save, client disconnect and close in call order."""

    def save():
        calls.append("save")
        if save_fails:
            raise OSError("disk full")

    def client_kill_filter(*args, **kwargs):
        calls.append("disconnect")
        if disconnect_fails:
            raise RuntimeError("kill failed")

    return SimpleNamespace(
        client=SimpleNamespace(save=save, client_kill_filter=client_kill_filter),
        close=lambda: calls.append("close"),
    )


def test_close_disconnects_other_clients_between_save_and_close(tmp_path):
    calls = []
    repo = FalkorLiteRepository(tmp_path / "graph.rdb")
    repo._db = _closing_db(calls)
    repo.close()
    assert calls == ["save", "disconnect", "close"]


def test_forced_close_disconnects_other_clients_between_save_and_close(tmp_path):
    calls = []
    repo = FalkorLiteRepository(tmp_path / "graph.rdb")
    repo._db = _closing_db(calls)
    repo.close(force=True)
    assert calls == ["save", "disconnect", "close"]


def test_forced_close_with_a_failed_save_still_disconnects_and_closes(tmp_path):
    calls = []
    repo = FalkorLiteRepository(tmp_path / "graph.rdb")
    repo._db = _closing_db(calls, save_fails=True)
    with pytest.raises(OSError, match="disk full"):
        repo.close(force=True)
    assert calls == ["save", "disconnect", "close"]
    assert repo._closed and repo._lock_fd is None


def _store_with_write_log(tmp_path):
    """A repository whose folder holds a write log with its marker, over a dead server."""
    from menhir.infrastructure import falkor_write_log as wl

    path = tmp_path / "graph.rdb"
    path.write_bytes(b"rdb")
    wl.log_path(path).mkdir()
    wl.marker_path(path).write_text("{}")
    repo = FalkorLiteRepository(path)
    repo._acquire_file_lock()
    return repo, wl


@pytest.mark.online
@pytest.mark.parametrize("force", [True, False])
def test_close_over_a_dead_server_keeps_the_write_log(tmp_path, force):
    pytest.importorskip("redis")
    from redis.exceptions import ConnectionError as RedisConnectionError

    repo, wl = _store_with_write_log(tmp_path)
    calls = []

    def dead(*_args, **_kwargs):
        raise RedisConnectionError("server is gone")

    repo._db = SimpleNamespace(
        client=SimpleNamespace(
            config_get=dead, redis_dir=None, settingregistryfile=None, client_kill_filter=dead,
        ),
        close=lambda: calls.append("close"),
    )
    with pytest.raises(RedisConnectionError):
        repo.close(force=force)
    assert wl.has_marker(repo.path) and wl.log_path(repo.path).is_dir()
    if force:
        assert repo._closed and repo._lock_fd is None and calls == ["close"]
    else:
        assert not repo._closed and calls == []
        repo._release_file_lock()


def test_plain_close_with_a_failed_save_disconnects_nothing(tmp_path):
    calls = []
    repo = FalkorLiteRepository(tmp_path / "graph.rdb")
    repo._db = _closing_db(calls, save_fails=True)
    with pytest.raises(OSError, match="disk full"):
        repo.close()
    assert calls == ["save"]
    assert not repo._closed


def test_a_failed_disconnect_still_closes_the_db_and_releases_the_lock(tmp_path):
    calls = []
    repo = FalkorLiteRepository(tmp_path / "graph.rdb")
    repo._acquire_file_lock()
    repo._db = _closing_db(calls, disconnect_fails=True)
    repo.close()
    assert calls == ["save", "disconnect", "close"]
    assert repo._closed and repo._lock_fd is None
    second = FalkorLiteRepository(tmp_path / "graph.rdb")
    second._acquire_file_lock()
    second.close()


def test_forced_close_raises_the_save_error_when_the_disconnect_also_fails(tmp_path):
    calls = []
    repo = FalkorLiteRepository(tmp_path / "graph.rdb")
    repo._db = _closing_db(calls, save_fails=True, disconnect_fails=True)
    with pytest.raises(OSError, match="disk full"):
        repo.close(force=True)
    assert calls == ["save", "disconnect", "close"]
    assert repo._closed and repo._lock_fd is None

def test_injected_backend_assembly_failure_does_not_silently_degrade(tmp_path, monkeypatch):
    from menhir.config import MemorySettings
    from menhir.core import bootstrap

    repo = FalkorLiteRepository(tmp_path / "graph.rdb")
    monkeypatch.setattr(repo, "graphiti_driver", lambda: object())

    def fail(*args, **kwargs):
        raise RuntimeError("matching Graphiti provider failed")

    monkeypatch.setattr(bootstrap.GraphitiClient, "from_settings_with_capabilities", fail)
    with pytest.raises(RuntimeError, match="matching Graphiti provider failed"):
        bootstrap.build_memory_services(MemorySettings(), graph_repository=repo)


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
@pytest.mark.parametrize("close_fails", [False, True])
def test_failure_to_set_the_time_limit_closes_the_server_and_frees_the_file(
    tmp_path, monkeypatch, error, close_fails
):
    calls = []

    def refuse(*args):
        calls.append(args)
        raise error("config refused")

    def close():
        calls.append("close")
        if close_fails:
            raise OSError("close failed")

    fake = SimpleNamespace(
        client=SimpleNamespace(execute_command=refuse, set_retry=lambda _retry: None), close=close
    )
    monkeypatch.setitem(
        sys.modules, "redislite.falkordb_client", SimpleNamespace(FalkorDB=lambda *a, **k: fake)
    )
    monkeypatch.setitem(sys.modules, "redislite", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "redis.backoff", SimpleNamespace(
        NoBackoff=lambda: None, ConstantBackoff=lambda _seconds: None,
    ))
    monkeypatch.setitem(sys.modules, "redis.retry", SimpleNamespace(Retry=lambda *a: None))
    monkeypatch.setitem(sys.modules, "redis", SimpleNamespace())
    repo = FalkorLiteRepository(tmp_path / "graph.rdb")
    with pytest.raises(error, match="config refused"):
        repo.execute("RETURN 1")
    assert calls == [("GRAPH.CONFIG", "SET", "TIMEOUT_MAX", 2**31 - 1), "close"]
    assert repo._db is None and repo._lock_fd is None


@pytest.mark.online
def test_opening_waits_for_a_server_that_is_not_accepting_connections_yet(
    tmp_path: Path, monkeypatch
) -> None:
    pytest.importorskip("redislite.falkordb_client")
    from redis.connection import UnixDomainSocketConnection
    from redis.exceptions import ConnectionError as RedisConnectionError

    connect = UnixDomainSocketConnection._connect
    refusals = [3]

    def refuse_then_connect(self):
        if refusals[0]:
            refusals[0] -= 1
            raise ConnectionRefusedError(111, "Connection refused")
        return connect(self)

    monkeypatch.setattr(UnixDomainSocketConnection, "_connect", refuse_then_connect)
    repo = FalkorLiteRepository(tmp_path / "memory.rdb", database="menhir_test")
    try:
        assert repo.execute("RETURN 1 AS one") == [{"one": 1}]
        assert refusals == [0]

        # Once open, a lost connection must surface at once: a retry could repeat a write.
        repo._get_db().client.connection_pool.disconnect()
        refusals[0] = 1
        with pytest.raises(RedisConnectionError):
            repo.execute("CREATE (:Once)")
        assert refusals == [0]
        assert repo.execute("MATCH (n:Once) RETURN count(n) AS n") == [{"n": 0}]
    finally:
        repo.close()


@pytest.mark.online
def test_a_write_past_its_time_limit_is_stopped_and_undone(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    write = "UNWIND range(1, 1000000) AS i CREATE (:Slow {i: i})"
    count = "MATCH (n:Slow) RETURN count(n) AS n"
    path = tmp_path / "memory.rdb"
    for opened in ("first", "again"):  # the setting is not stored, so every open must set it
        repo = FalkorLiteRepository(path, database="menhir_test")
        try:
            with pytest.raises(Exception, match="(?i)timed out"):
                repo.execute(write, timeout_s=0.02)
            assert repo.execute(count) == [{"n": 0}], opened
            config = repo._get_db().client.execute_command
            # Either setting would also stop a statement that passes no limit, such as an erase.
            assert config("GRAPH.CONFIG", "GET", "TIMEOUT_DEFAULT")[1] == 0
            assert config("GRAPH.CONFIG", "GET", "TIMEOUT_MAX")[1] == 2**31 - 1
        finally:
            repo.close()


@pytest.mark.online
def test_a_merge_stopped_at_its_time_limit_frees_its_pair(tmp_path: Path, monkeypatch) -> None:
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.correlation_queries import CorrelationRepository
    from menhir.infrastructure.graph_operations import GraphOperationsJournal
    from menhir.services.merge_coordinator import MergeCoordinator

    repo = FalkorLiteRepository(tmp_path / "memory.rdb", database="menhir_test")
    execute = repo.execute

    def slow_mutation(query, params=None, *, timeout_s=None, **kwargs):
        if timeout_s is not None:  # only the merge itself passes a limit
            query = f"UNWIND range(1, 5000000) AS i WITH count(i) AS i {query}"
            timeout_s = 0.02
        return execute(query, params, timeout_s=timeout_s, **kwargs)

    try:
        for uuid in ("survivor", "absorbed"):
            execute(
                "CREATE (:Entity {uuid: $uuid, name: $uuid, namespace: 'n', group_id: 'n', "
                "freshness: 'ACTIVE', scope: 'PERSISTENT', source: 'codex', "
                "created_at: '2026-01-01T00:00:00Z'})",
                {"uuid": uuid},
            )
        journal = GraphOperationsJournal(db_path=tmp_path / "saga.db")
        merger = MergeCoordinator(graph_adapter=CorrelationRepository(repo), journal=journal)
        pair = {"survivor_uuid": "survivor", "absorbed_uuid": "absorbed", "similarity": 0.97}
        with monkeypatch.context() as patch:
            patch.setattr(repo, "execute", slow_mutation)
            with pytest.raises(Exception, match="(?i)timed out"):
                merger.merge(**pair)
        assert execute("MATCH (e:Entity) RETURN count(e) AS n") == [{"n": 2}]
        with sqlite3.connect(journal.db_path) as conn:
            assert conn.execute("SELECT state FROM graph_operations").fetchall() == [("FAILED",)]
            assert conn.execute("SELECT count(*) FROM graph_operation_locks").fetchone() == (0,)
        assert merger.merge(**pair)["merged"] == 1
    finally:
        repo.close()


@pytest.mark.online
@pytest.mark.asyncio
async def test_neither_falkor_connection_gives_up_on_a_long_statement(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    repo = FalkorLiteRepository(tmp_path / "memory.rdb", database="menhir_test")
    try:
        repo.execute("RETURN 1 AS one")
        driver = repo.graphiti_driver()
        if driver._init_task is not None:
            await driver._init_task
        pools = (
            repo._get_db().client.connection_pool,
            driver.client.connection.connection_pool,
        )
        # The key must be present: when it is missing, redis-py applies its own 5 second default.
        assert [pool.connection_kwargs["socket_timeout"] for pool in pools] == [None, None]
    finally:
        if repo._driver is not None:
            await repo._driver.close()
        repo.close()


@pytest.mark.online
@pytest.mark.asyncio
async def test_shared_bootstrap_temporal_graphiti_and_restart(tmp_path: Path, monkeypatch):
    pytest.importorskip("redislite.falkordb_client")
    from graphiti_core.nodes import EntityNode

    from menhir.config import MemorySettings
    from menhir.core.bootstrap import build_memory_services, prepare_memory_runtime

    repo = FalkorLiteRepository(tmp_path / "memory.rdb", database="menhir_test")
    built = None
    try:
        built = build_memory_services(MemorySettings(local_llm_embed_model="test-embedding"), graph_repository=repo)
        driver = repo.graphiti_driver()
        original_pid = repo._get_db().client.pid
        assert repo._get_db().client.connection_pool.connection_kwargs["retry"].get_retries() == 0
        assert driver.client.connection.connection_pool.connection_kwargs["retry"].get_retries() == 0
        assert built.neo4j is repo and built.graph_adapter.neo4j is repo
        assert built.graphiti_client.client.driver is driver
        if driver._init_task is not None:
            await driver._init_task
        repo.execute("CREATE (:Entity {uuid:'legacy-schema',source:'user',user_flagged:true})")
        assert not built.graph_adapter.phase_one_schema_ready()
        execute = repo.execute

        def interrupted_backfill(query, *args, **kwargs):
            if "SET n.type" in query:
                raise RuntimeError("injected data-backfill interruption")
            return execute(query, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(repo, "execute", interrupted_backfill)
            with pytest.raises(RuntimeError, match="schema remains absent"):
                await prepare_memory_runtime(built)
        assert not built.graph_adapter.phase_one_schema_ready(), "operational DDL hid failed data defaults"
        ready = await prepare_memory_runtime(built)
        assert ready["schema"]["status"] == "ok" and not ready["schema"]["skipped"]
        assert built.graph_adapter.phase_one_schema_ready()
        assert repo.execute(
            "MATCH (n:Entity {uuid:'legacy-schema'}) RETURN n.source AS source,n.user_flagged AS flagged"
        ) == [{"source": "user", "flagged": True}]
        assert (await prepare_memory_runtime(built))["schema"]["skipped"]
        today = datetime.now(UTC).date().isoformat()
        reminder = built.graph_adapter.create_temporal(
            content="native runtime reminder", target_date=today, namespace="tenant-a"
        )
        assert [r["uuid"] for r in built.graph_adapter.list_temporal_in_window(namespace="tenant-a")] == [
            reminder["uuid"]
        ]
        assert built.graph_adapter.list_temporal_in_window(namespace="tenant-b") == []
        assert built.graph_adapter.complete_temporal(reminder["uuid"])
        assert not built.graph_adapter.complete_temporal(reminder["uuid"])
        assert built.graph_adapter.list_temporal_in_window(namespace="tenant-a") == []
        instant = datetime(2026, 11, 5, 2, tzinfo=timezone(timedelta(hours=2)))
        node = EntityNode(uuid="shared-node", name="shared", group_id="tenant-a", created_at=instant)
        await driver.entity_node_ops.save(driver, node)
        restored = await driver.entity_node_ops.get_by_uuid(driver, "shared-node", "tenant-a")
        assert decode_instant(restored.created_at) == decode_instant(instant)
        assert repo.execute("MATCH (n:Entity {uuid:'shared-node'}) RETURN n.created_at AS instant") == [
            {"instant": encode_instant(instant)}
        ]
        # Actual store-side comparisons use canonical instants; equivalent offsets share identity.
        assert repo.execute(
            "MATCH (n:Entity {uuid:'shared-node'}) WHERE n.created_at <= $bound RETURN n.uuid AS uuid",
            {"bound": encode_instant("2026-11-05T00:00:00Z")},
        ) == [{"uuid": "shared-node"}]
    finally:
        if built is not None:
            await built.graphiti_client.close()
        elif repo._driver is not None:
            await repo._driver.close()
        repo.close()
    reopened = FalkorLiteRepository(repo.path, database=repo.database)
    try:
        assert reopened._get_db().client.pid != original_pid, "restart reattached to the old server"
        assert reopened.execute("MATCH (n:Entity {uuid:'shared-node'}) RETURN n.name AS name") == [{"name": "shared"}]
    finally:
        reopened.close()


@pytest.mark.online
def test_snapshot_identity_survives_reopen_and_copy(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    from menhir.cli.ingest_replay import store_id as _store_id
    from menhir.infrastructure.graph_backend import build_graph_backend
    from menhir.services.ingest_apply import run_identity, snapshot_identity

    def approval_identity(repo: FalkorLiteRepository) -> str:
        snapshot = snapshot_identity(
            repo, generation="test", dataset_sha256="a" * 64, database=repo.database
        )
        return run_identity(snapshot=snapshot, namespaces=["default"], dimension=2)

    path = tmp_path / "source.rdb"
    copy = tmp_path / "copy.rdb"
    source = FalkorLiteRepository(path)
    try:
        source_backend = build_graph_backend(source)
        assert source_backend.replay_target_is_empty()
        approved = approval_identity(source)
        source_id = _store_id(source_backend)
        assert source_backend.replay_target_is_empty(), "identity bookkeeping created graph data"
        copyfile(path, copy)  # The identity must already be on disk before approval is returned.
    finally:
        source.close()

    for candidate in (path, copy):
        reopened = FalkorLiteRepository(candidate)
        try:
            assert approval_identity(reopened) == approved
            assert _store_id(build_graph_backend(reopened)) == source_id
        finally:
            reopened.close()


@pytest.mark.online
def test_snapshot_identity_distinguishes_graph_and_store(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    from menhir.cli.ingest_replay import store_id as _store_id
    from menhir.infrastructure.graph_backend import build_graph_backend
    from menhir.services.ingest_apply import run_identity, snapshot_identity

    def approval_identity(repo: FalkorLiteRepository) -> str:
        snapshot = snapshot_identity(
            repo, generation="test", dataset_sha256="a" * 64, database=repo.database
        )
        return run_identity(snapshot=snapshot, namespaces=["default"], dimension=2)

    path = tmp_path / "source.rdb"
    source = FalkorLiteRepository(path)
    try:
        approved = approval_identity(source)
        source_id = _store_id(build_graph_backend(source))
    finally:
        source.close()

    for other in (
        FalkorLiteRepository(path, database="different_graph"),
        FalkorLiteRepository(tmp_path / "new.rdb"),
    ):
        try:
            assert approval_identity(other) != approved
            assert _store_id(build_graph_backend(other)) != source_id
        finally:
            other.close()


def test_snapshot_identity_retries_persistence_after_failure(tmp_path: Path) -> None:
    values: dict[str, str] = {}
    saves = 0

    def set_if_absent(key: str, value: str, *, nx: bool) -> bool:
        assert nx
        if key in values:
            return False
        values[key] = value
        return True

    def save() -> bool:
        nonlocal saves
        saves += 1
        if saves == 1:
            raise OSError("store not writable")
        return True

    repo = FalkorLiteRepository(tmp_path / "graph.rdb")
    repo._db = SimpleNamespace(client=SimpleNamespace(get=values.get, set=set_if_absent, save=save))
    with pytest.raises(OSError, match="store not writable"):
        repo.snapshot_store_identity()

    identity = repo.snapshot_store_identity()
    assert identity == repo.snapshot_store_identity()
    assert saves == 2


def test_project_parameter_binding_preserves_literals_and_comments():
    # The project publication binds its parameters through the command plan's binder (#1175).
    from menhir.infrastructure.falkor_atomic import _bind_parameters

    query = "RETURN $value, '$value datetime()', `$value` // $missing\n/* $missing */"
    assert _bind_parameters(
        query, {"value": "untrusted '$value'"}, "mx_p0"
    ) == (
        "RETURN $mx_p0.value, '$value datetime()', `$value` // $missing\n/* $missing */"
    )
    with pytest.raises(ValueError, match="missing atomic write parameter"):
        _bind_parameters("RETURN $missing", {}, "mx_p0")


@pytest.mark.parametrize(
    "field,value",
    [
        ("project_id", "other"),
        ("identity_generation", 99),
        ("root_path", "elsewhere"),
        ("scan_generation", 0),
    ],
)
def test_project_preparation_refuses_invalid_claim_before_queries(
    tmp_path, monkeypatch, field, value
):
    from menhir.infrastructure.project_identity_binding import root_key_for
    from menhir.infrastructure.structure_write_fence import IdentityClaim

    scan = SimpleNamespace(
        project_id="project", identity_generation=1, root_path="root", scan_generation=1
    )
    claim = IdentityClaim("project", root_key_for("root"), 1, "host")
    setattr(scan, field, value)
    repo = FalkorLiteRepository(tmp_path / "never-opened.rdb")

    def forbidden(*args, **kwargs):
        raise AssertionError("invalid project claim reached the graph")

    monkeypatch.setattr(repo, "execute", forbidden)
    with pytest.raises(ValueError):
        repo.publish_project(claim, scan, "session", "user")
    repo.close()


def test_namespace_fence_locks_normalize_and_prevent_opposite_order_deadlock():
    import threading

    from menhir.infrastructure.falkor import NamespaceFenceLocks

    locks = NamespaceFenceLocks()
    assert locks.normalize_keys([None, "", "  ", "b", "a", "b"]) == ("a", "b", "default")

    errors: list[BaseException] = []
    completed = 0
    done_lock = threading.Lock()

    def worker(order: list[str]) -> None:
        nonlocal completed
        try:
            for _ in range(25):
                with locks.hold(order) as held:
                    assert held == ("alpha", "beta")
            with done_lock:
                completed += 1
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=(["beta", "alpha"],))
    t2 = threading.Thread(target=worker, args=(["alpha", "beta"],))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert not t1.is_alive() and not t2.is_alive()
    assert errors == [] and completed == 2


@pytest.mark.asyncio
async def test_namespace_fence_locks_serialize_sync_and_async_without_blocking_loop():
    import asyncio
    import threading

    from menhir.infrastructure.falkor import NamespaceFenceLocks

    locks = NamespaceFenceLocks()
    events: list[str] = []
    sync_entered = threading.Event()
    release_sync = threading.Event()

    def sync_holder() -> None:
        with locks.hold(["tenant-a"]):
            events.append("sync_enter")
            sync_entered.set()
            release_sync.wait(timeout=5)
            events.append("sync_exit")

    thread = threading.Thread(target=sync_holder)
    thread.start()
    assert sync_entered.wait(timeout=5)

    async def async_waiter() -> None:
        async with locks.hold_async(["tenant-a"]):
            events.append("async_enter")
            events.append("async_exit")

    task = asyncio.create_task(async_waiter())
    # Event loop stays responsive while async_waiter is waiting on the sync holder.
    await asyncio.sleep(0.02)
    assert events == ["sync_enter"]
    release_sync.set()
    await asyncio.wait_for(task, timeout=5)
    thread.join(timeout=5)
    assert events == ["sync_enter", "sync_exit", "async_enter", "async_exit"]


@pytest.mark.asyncio
async def test_namespace_fence_locks_cancellation_does_not_leak_lock():
    import asyncio
    import threading

    from menhir.infrastructure.falkor import NamespaceFenceLocks

    locks = NamespaceFenceLocks()
    sync_entered = threading.Event()
    release_sync = threading.Event()

    def sync_holder() -> None:
        with locks.hold(["tenant-cancel"]):
            sync_entered.set()
            release_sync.wait(timeout=5)

    thread = threading.Thread(target=sync_holder)
    thread.start()
    assert sync_entered.wait(timeout=5)

    async def doomed_waiter() -> None:
        async with locks.hold_async(["tenant-cancel"]):
            await asyncio.sleep(10)

    task = asyncio.create_task(doomed_waiter())
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    release_sync.set()
    thread.join(timeout=5)

    # Lock must not be leaked: a subsequent acquire must succeed immediately.
    acquired = False
    async with asyncio.timeout(2):
        async with locks.hold_async(["tenant-cancel"]):
            acquired = True
    assert acquired


def test_force_close_releases_db_and_lock_even_when_save_raises(tmp_path):
    calls = []

    def fail_save():
        raise OSError("disk full")

    repo = FalkorLiteRepository(tmp_path / "force_close.rdb")
    repo._acquire_file_lock()
    repo._db = SimpleNamespace(
        client=SimpleNamespace(save=fail_save), close=lambda: calls.append("close")
    )
    with pytest.raises(OSError, match="disk full"):
        repo.close(force=True)
    assert repo._closed and calls == ["close"]
    # Lock file was released so another owner can acquire it immediately.
    second = FalkorLiteRepository(tmp_path / "force_close.rdb")
    second._acquire_file_lock()
    second.close()


def test_exclusive_file_lock_refuses_second_owner_and_releases_on_close(tmp_path):
    first = FalkorLiteRepository(tmp_path / "exclusive.rdb")
    second = FalkorLiteRepository(tmp_path / "exclusive.rdb")
    first._acquire_file_lock()
    try:
        with pytest.raises(RuntimeError, match="lock is already held"):
            second._acquire_file_lock()
    finally:
        first.close()
    second._acquire_file_lock()
    second.close()


def _failing_save_repo(path: Path) -> tuple[FalkorLiteRepository, list[str]]:
    calls: list[str] = []

    def fail_save():
        raise OSError("disk full")

    repo = FalkorLiteRepository(path)
    repo._acquire_file_lock()
    repo._db = SimpleNamespace(
        client=SimpleNamespace(save=fail_save), close=lambda: calls.append("close")
    )
    return repo, calls


def test_release_graph_store_propagates_failed_save_and_releases_lock(tmp_path):
    from menhir.infrastructure.graph_backend import release_graph_store

    repo, calls = _failing_save_repo(tmp_path / "release.rdb")
    with pytest.raises(OSError, match="disk full"):
        release_graph_store(repo)
    assert repo._closed and calls == ["close"]
    second = FalkorLiteRepository(tmp_path / "release.rdb")
    second._acquire_file_lock()
    second.close()


def test_falkor_backend_close_propagates_failed_save_and_releases_lock(tmp_path):
    from menhir.infrastructure.falkor_backend import FalkorBackend

    repo, calls = _failing_save_repo(tmp_path / "backend_close.rdb")
    backend = FalkorBackend(repo)
    with pytest.raises(OSError, match="disk full"):
        backend.close()
    assert repo._closed and calls == ["close"]
    second = FalkorLiteRepository(tmp_path / "backend_close.rdb")
    second._acquire_file_lock()
    second.close()


def test_release_graph_store_calls_close_on_object_without_exit():
    from menhir.infrastructure.graph_backend import release_graph_store

    calls: list[str] = []

    class _CloseOnly:
        def close(self) -> None:
            calls.append("close")

    release_graph_store(_CloseOnly())
    assert calls == ["close"]


@pytest.mark.asyncio
async def test_shared_falkor_session_returns_data_and_fences_publish_writes(tmp_path, monkeypatch):
    from menhir.infrastructure import falkor as falkor_mod

    class _BaseSession:
        def __init__(self, graph):
            self.graph = graph

    class _FakeGraph:
        def __init__(self):
            self.calls = []

        async def query(self, cypher, params):
            self.calls.append((cypher, params))
            return SimpleNamespace(header=[(1, "ok")], result_set=[[1]])

    repo = FalkorLiteRepository(tmp_path / "session.rdb")
    session_cls = falkor_mod._build_shared_falkor_session_class(_BaseSession, repo)
    graph = _FakeGraph()
    session = session_cls(graph)

    res = await session.run("RETURN 1 AS ok", value="a\x00b")
    assert res.data() == [{"ok": 1}]
    assert graph.calls[-1][1] == {"value": "ab"}

    batch_res = await session.run([("CREATE (:A)", {"x": 1}), ("CREATE (:B)", {"y": 2})])
    assert batch_res.data() == []

    cleanups: list[tuple[str, str]] = []

    def fake_cleanup(_repo, *, q_uuid, episode_uuid):
        cleanups.append((q_uuid, episode_uuid))
        return {"twins_deleted": 1, "pruned_edges": 0}

    monkeypatch.setattr(falkor_mod, "cleanup_unlinked_twin", fake_cleanup)

    class PublishFenced(Exception):
        pass

    # S1 W4: the fence key is read from the queue node; model the node's stored namespace.
    monkeypatch.setattr(repo, "execute", lambda *_a, **_k: [{"node_key": "tenant-a"}])

    fence = SimpleNamespace(
        claim=SimpleNamespace(
            q_uuid="q-1",
            namespace_key="tenant-a",
            reserved_twin_uuid="twin-1",
        )
    )
    sent = len(graph.calls)

    async def vetoed(_tx, **kwargs):
        raise PublishFenced("epoch_moved")

    with pytest.raises(PublishFenced):
        await session.execute_write(vetoed, publish_fence=fence, fence_episode_uuid="twin-1")

    async def mid_publish_crash(tx, **kwargs):
        await tx.run("CREATE (:Episodic {uuid: $u})", u="twin-1")
        raise RuntimeError("injected mid-publish failure")

    with pytest.raises(RuntimeError, match="injected mid-publish failure"):
        await session.execute_write(mid_publish_crash, publish_fence=fence, fence_episode_uuid="twin-1")

    # #1483: a fenced publish is composed and sent as one command, so a raise before the send
    # writes nothing and needs no twin cleanup.
    assert len(graph.calls) == sent
    assert cleanups == []

    async def unfenced_hooks(tx, **kwargs):
        await tx.run("CREATE (:Episodic {uuid: $u})", u="twin-1")

    from menhir.infrastructure.falkor_publish import FalkorPublishNotComposed

    with pytest.raises(FalkorPublishNotComposed):
        await session.execute_write(unfenced_hooks, publish_fence=fence, fence_episode_uuid="twin-1")
    assert len(graph.calls) == sent


def test_sweep_unlinked_reserved_twins_skips_linked_and_cleans_unlinked(tmp_path, monkeypatch):
    from menhir.infrastructure.falkor import sweep_unlinked_reserved_twins

    repo = FalkorLiteRepository(tmp_path / "sweep.rdb")
    executed: list[tuple[str, dict | None]] = []

    def fake_execute(query, params=None, **kwargs):
        executed.append((query, params))
        if "reserved_twin_uuids" in query:
            return [
                {
                    "q_uuid": "q-1",
                    "resolved": "twin-linked",
                    "reserved": ["twin-linked", "twin-orphan"],
                    "namespace_key": "tenant-a",
                }
            ]
        return [{"twins_deleted": 1, "pruned_edges": 2}]

    monkeypatch.setattr(repo, "execute", fake_execute)
    result = sweep_unlinked_reserved_twins(repo)
    assert result == {"twins_deleted": 1, "pruned_edges": 2}
    cleanup_calls = [params for q, params in executed if "DETACH DELETE g" in q]
    assert cleanup_calls == [{"q_uuid": "q-1", "episode_uuid": "twin-orphan"}]


@pytest.mark.asyncio
async def test_namespace_fence_locks_hold_async_cancel_after_worker_acquire_does_not_leak(
    monkeypatch,
):
    import asyncio

    from menhir.infrastructure.falkor import NamespaceFenceLocks

    locks = NamespaceFenceLocks()
    real_to_thread = asyncio.to_thread

    async def _cancel_after_worker_returns(func, *args, **kwargs):
        result = await real_to_thread(func, *args, **kwargs)
        assert result is True
        # Simulate cancellation landing after the worker acquires the lock and transfers
        # ownership, before hold_async resumes to append the lock to its local list.
        raise asyncio.CancelledError()

    monkeypatch.setattr(asyncio, "to_thread", _cancel_after_worker_returns)

    with pytest.raises(asyncio.CancelledError):
        async with locks.hold_async(["tenant-a"]):
            pytest.fail("must not enter body after cancellation")

    # Restore real to_thread and prove the lock was released and is immediately acquirable.
    monkeypatch.setattr(asyncio, "to_thread", real_to_thread)
    with locks.hold(["tenant-a"]) as held_sync:
        assert held_sync == ("tenant-a",)
    async with locks.hold_async(["tenant-a"]) as held_async:
        assert held_async == ("tenant-a",)
