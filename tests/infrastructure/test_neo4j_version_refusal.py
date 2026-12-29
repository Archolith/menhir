"""A Neo4j server older than 2026.11 is refused before any statement is sent.

Every place that opens a driver reads the server's version over the handshake and raises
``Neo4jServerTooOld`` (or, in preflight, reports ``unsupported_version``) without touching the
database. These tests cover that refusal on each path -- the sync repository, the Graphiti
async driver, ``menhir up``/preflight, and ``menhir serve`` -- and finish with a source guard:
a new driver construction cannot appear without importing the version helper.
"""

from __future__ import annotations

import ast
import asyncio
import io
import re
import socket
import tokenize
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import neo4j
import pytest
from neo4j.exceptions import ServiceUnavailable

from menhir.cli import serve_ops as serve_ops_module
from menhir.cli.up import tier_report, wait_for_neo4j
from menhir.config import MemorySettings
from menhir.core import runtime_preflight as rp
from menhir.infrastructure.neo4j import Neo4jRepository
from menhir.infrastructure.neo4j_backend import Neo4jBackend
from menhir.infrastructure.neo4j_version import (
    Neo4jServerTooOld,
    check_server_agent,
)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("restore_process_env")]

_DOCS_URL = (
    "https://github.com/Archolith/menhir/blob/main/docs/post-install.md#moving-from-neo4j-5"
)

#: (agent, what the refusal must show) -- readable versions, then unreadable handshakes.
_REFUSED_AGENTS = [
    ("Neo4j/5.26.35", "Neo4j 5.26.35"),
    ("Neo4j/5.26", "Neo4j 5.26"),
    ("Neo4j/2025.12.1", "Neo4j 2025.12.1"),
    ("Neo4j/2026.10.0", "Neo4j 2026.10.0"),
    ("", "version could not be read (reported '')"),
    ("garbage", "version could not be read (reported 'garbage')"),
    (None, "version could not be read (reported '')"),
]

_ACCEPTED_AGENTS = ("Neo4j/2026.11.0", "Neo4j/2026.11-aura", "Neo4j/2027.1.0")


# ---------------------------------------------------------------- 1. the parser table


@pytest.mark.parametrize(("agent", "shown"), _REFUSED_AGENTS, ids=[str(a) for a, _ in _REFUSED_AGENTS])
def test_check_server_agent_refuses_old_and_unreadable_servers(agent: object, shown: str) -> None:
    with pytest.raises(Neo4jServerTooOld) as refusal:
        check_server_agent(agent)

    message = str(refusal.value)
    assert shown in message
    assert "Menhir needs Neo4j 2026.11.0 or newer" in message
    assert "changed nothing" in message
    assert "Moving from Neo4j 5" in message
    assert _DOCS_URL in message


@pytest.mark.parametrize("agent", _ACCEPTED_AGENTS)
def test_check_server_agent_accepts_the_minimum_and_newer(agent: str) -> None:
    assert check_server_agent(agent) is None


# ---------------------------------------------------------------- sync repository fakes


class _Record:
    def __init__(self, row: dict[str, Any]) -> None:
        self._row = row

    def data(self) -> dict[str, Any]:
        return dict(self._row)


class _Transaction:
    def __init__(self, driver: "_Driver") -> None:
        self._driver = driver

    def run(self, statement: object, **params: Any) -> list[_Record]:
        return self._driver.session().run(statement, **params)

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass


class _Session:
    def __init__(self, driver: "_Driver") -> None:
        self._driver = driver

    def __enter__(self) -> "_Session":
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def run(self, statement: object, **params: Any) -> list[_Record]:
        self._driver.statements.append(str(statement))
        return [_Record(row) for row in self._driver.rows]

    def begin_transaction(self, **options: Any) -> _Transaction:
        return _Transaction(self._driver)


class _Driver:
    """A fake sync driver: one reported server agent, recording statements, sessions and closes."""

    def __init__(self, agent: str | None, *, rows: list[dict[str, Any]] | None = None) -> None:
        self.agent = agent
        self.rows = list(rows or [])
        self.statements: list[str] = []
        self.sessions = 0
        self.closes = 0

    def get_server_info(self) -> SimpleNamespace:
        return SimpleNamespace(agent=self.agent)

    def session(self, database: str | None = None) -> _Session:
        self.sessions += 1
        return _Session(self)

    def close(self) -> None:
        self.closes += 1


class _HandshakeFails(_Driver):
    """A driver whose version handshake fails as an unreachable server does."""

    def __init__(self) -> None:
        super().__init__(agent=None)

    def get_server_info(self) -> SimpleNamespace:
        raise ServiceUnavailable("Connection refused")


class _GraphDatabase:
    """``neo4j.GraphDatabase`` stand-in handing out prepared drivers in order."""

    def __init__(self, *drivers: _Driver) -> None:
        self._drivers = list(drivers)
        self.created: list[_Driver] = []
        self.calls: list[dict[str, Any]] = []

    def driver(self, uri: str, auth: tuple[str, str], **config: Any) -> _Driver:
        self.calls.append({"uri": uri, "auth": auth, **config})
        driver = self._drivers.pop(0)
        self.created.append(driver)
        return driver


def _repository() -> Neo4jRepository:
    return Neo4jRepository(uri="bolt://localhost:7687", database="neo4j", user="neo4j", password="pw")


# ---------------------------------------------------------------- 2. repository refuses


def test_repository_refuses_an_old_server_before_running_any_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused = [_Driver("Neo4j/5.26.35"), _Driver("Neo4j/5.26.35")]
    database = _GraphDatabase(*refused)
    monkeypatch.setattr("menhir.infrastructure.neo4j.GraphDatabase", database)
    repo = _repository()

    with pytest.raises(Neo4jServerTooOld):
        repo.execute("RETURN 1")
    assert repo._driver is None

    with pytest.raises(Neo4jServerTooOld):
        repo.execute_write(lambda tx: tx.execute("X"))
    assert repo._driver is None

    assert [driver.statements for driver in refused] == [[], []], "no statement reached the server"
    assert all(driver.sessions == 0 for driver in refused)
    assert all(driver.closes == 1 for driver in refused), "a refused driver is closed again"
    assert len(database.created) == 2


# ---------------------------------------------------------------- 3. connection failure vs version


def test_connection_failure_propagates_then_an_old_server_is_refused_by_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unreachable = _HandshakeFails()
    old = _Driver("Neo4j/5.26.35")
    monkeypatch.setattr("menhir.infrastructure.neo4j.GraphDatabase", _GraphDatabase(unreachable, old))
    repo = _repository()

    with pytest.raises(ServiceUnavailable):
        repo.execute("RETURN 1")
    assert repo._driver is None
    assert unreachable.closes == 1

    with pytest.raises(Neo4jServerTooOld) as refusal:
        repo.execute("RETURN 1")
    assert not isinstance(refusal.value, ServiceUnavailable)
    assert "5.26.35" in str(refusal.value)
    assert repo._driver is None
    assert old.statements == []
    assert old.sessions == 0
    assert old.closes == 1


# ---------------------------------------------------------------- 4. supported server after refusal


def test_repository_uses_the_next_server_when_it_is_supported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = _Driver("Neo4j/5.26.35")
    supported = _Driver("Neo4j/2026.11.0", rows=[{"n": 1}])
    monkeypatch.setattr("menhir.infrastructure.neo4j.GraphDatabase", _GraphDatabase(old, supported))
    repo = _repository()

    with pytest.raises(Neo4jServerTooOld):
        repo.execute("RETURN 1 AS n")
    assert repo._driver is None
    assert old.statements == []

    rows = repo.execute("RETURN 1 AS n")
    assert rows == [{"n": 1}]
    assert repo._driver is supported
    assert supported.statements == ["RETURN 1 AS n"]


# ---------------------------------------------------------------- 5. Graphiti async driver


class _FakeAsyncTransaction:
    def __init__(self, client: "_FakeAsyncClient") -> None:
        self._client = client
        self.commits = 0
        self.rollbacks = 0

    async def run(self, statement: str, **kwargs: Any) -> None:
        self._client.statements.append(statement)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


class _FakeAsyncSession:
    def __init__(self, client: "_FakeAsyncClient") -> None:
        self._client = client

    async def __aenter__(self) -> "_FakeAsyncSession":
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def run(self, statement: str, **kwargs: Any) -> None:
        self._client.statements.append(statement)

    async def begin_transaction(self) -> _FakeAsyncTransaction:
        transaction = _FakeAsyncTransaction(self._client)
        self._client.transactions.append(transaction)
        return transaction


class _FakeAsyncClient:
    """The async neo4j client stand-in: one server agent, every statement and close recorded."""

    def __init__(self, agent: str) -> None:
        self.agent = agent
        self.statements: list[str] = []
        self.server_info_reads = 0
        self.closes = 0
        self.transactions: list[_FakeAsyncTransaction] = []

    async def get_server_info(self) -> SimpleNamespace:
        self.server_info_reads += 1
        return SimpleNamespace(agent=self.agent)

    async def execute_query(self, statement: str, **kwargs: Any) -> None:
        self.statements.append(statement)

    def session(self, database: str | None = None) -> _FakeAsyncSession:
        return _FakeAsyncSession(self)

    async def close(self) -> None:
        self.closes += 1


_STORE = SimpleNamespace(
    uri="bolt://localhost:7687",
    user="neo4j",
    password="pw",
    database="neo4j",
)


def _install_fake_async_client(monkeypatch: pytest.MonkeyPatch, client: _FakeAsyncClient) -> list[dict[str, Any]]:
    """Replace ``neo4j.AsyncGraphDatabase.driver`` so building the driver opens no connection."""
    created: list[dict[str, Any]] = []

    def _driver(uri: str, *, auth: Any = None, **config: Any) -> _FakeAsyncClient:
        created.append({"uri": uri, "auth": auth, **config})
        return client

    monkeypatch.setattr(neo4j.AsyncGraphDatabase, "driver", _driver)
    return created


async def _refusal_paths(driver: Any) -> None:
    """Every statement path of a fresh Menhir driver must refuse an old server."""
    init_task = driver._init_task
    assert init_task is not None, "the constructor schedules an index build when a loop is running"

    with pytest.raises(Neo4jServerTooOld):
        await init_task
    with pytest.raises(Neo4jServerTooOld):
        await driver.build_indices_and_constraints()
    with pytest.raises(Neo4jServerTooOld):
        await driver.execute_query("RETURN 1 AS ok")
    with pytest.raises(Neo4jServerTooOld):
        async with driver.session() as session:
            await session.run("RETURN 2 AS ok")
    with pytest.raises(Neo4jServerTooOld):
        async with driver.transaction() as tx:
            await tx.run("RETURN 3 AS ok")


def test_graphiti_driver_refuses_an_old_server_on_every_statement_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeAsyncClient("Neo4j/5.26.35")
    created = _install_fake_async_client(monkeypatch, client)

    async def _scenario() -> None:
        driver = Neo4jBackend(_STORE).build_graphiti_driver()
        await _refusal_paths(driver)

    asyncio.run(_scenario())

    assert len(created) == 1
    assert client.server_info_reads == 5
    assert client.statements == [], "no statement reached the old server"
    assert client.transactions == []


async def _supported_path(client: _FakeAsyncClient) -> tuple[Any, list[str]]:
    driver = Neo4jBackend(_STORE).build_graphiti_driver()
    init_task = driver._init_task
    assert init_task is not None, "the constructor schedules an index build when a loop is running"
    await init_task
    scheduled = list(client.statements)

    await driver.build_indices_and_constraints()
    await driver.execute_query("RETURN 1 AS ok", params={})
    async with driver.session() as session:
        await session.run("RETURN 2 AS ok")
    async with driver.transaction() as tx:
        await tx.run("RETURN 3 AS ok")
    return driver, scheduled


def test_graphiti_driver_runs_every_statement_path_on_a_supported_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeAsyncClient("Neo4j/2026.11.0")
    _install_fake_async_client(monkeypatch, client)

    driver, scheduled = asyncio.run(_supported_path(client))

    assert scheduled, "the background index build scheduled by the constructor must reach the server"
    assert len(client.statements) == 2 * len(scheduled) + 3
    assert client.statements.count("RETURN 1 AS ok") == 1
    assert client.statements.count("RETURN 2 AS ok") == 1
    assert client.statements.count("RETURN 3 AS ok") == 1
    assert [transaction.commits for transaction in client.transactions] == [1]
    assert [transaction.rollbacks for transaction in client.transactions] == [0]
    assert driver._menhir_supported is True


# ---------------------------------------------------------------- 6. preflight, tier report, wait


def test_probe_neo4j_reports_unsupported_version_and_records_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = _Driver("Neo4j/5.26.35")
    database = _GraphDatabase(old)
    monkeypatch.setattr("menhir.infrastructure.neo4j.GraphDatabase", database)

    status = rp.probe_neo4j("bolt://localhost:7687", "neo4j", "pw")

    assert status == "unsupported_version"
    detail = rp.last_neo4j_detail()
    assert "5.26.35" in detail
    assert "2026.11.0" in detail
    assert "Moving from Neo4j 5" in detail
    assert old.statements == []
    assert old.sessions == 0
    assert old.closes == 1


def test_preflight_reports_the_refusal_and_up_does_not_wait_for_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = MemorySettings(
        graph_backend="neo4j",
        graphiti_provider="local",
        local_llm_chat_model="m",
        local_llm_embed_model="e",
    )
    monkeypatch.setattr("menhir.infrastructure.neo4j.GraphDatabase", _GraphDatabase(_Driver("Neo4j/5.26.35")))
    monkeypatch.setattr(rp, "check_graphiti_dependency", lambda: True)
    monkeypatch.setattr(rp, "expected_graphiti_embedding_dimension", lambda settings: None)
    monkeypatch.setattr(rp, "check_llama_connectivity", lambda **kwargs: True)

    caps = rp.collect_runtime_capabilities(settings, require_venv=False)

    assert caps.neo4j_ready is False
    assert caps.neo4j_status == "unsupported_version"
    refusal = rp.last_neo4j_detail()
    assert "5.26.35" in refusal
    assert refusal in caps.failures
    assert "Moving from Neo4j 5" in refusal

    graph_row = next(
        line for line in tier_report(caps, settings) if line.capability.startswith("neo4j: reachable")
    )
    assert graph_row.ready is False
    assert "Moving from Neo4j 5" in graph_row.render()

    probed: list[int] = []
    slept: list[float] = []

    def _probe(*args: object) -> str:
        probed.append(1)
        return "unsupported_version"

    status = wait_for_neo4j(
        uri="bolt://localhost:7687",
        user="neo4j",
        password="pw",
        timeout_s=60.0,
        probe=_probe,
        sleep=slept.append,
        clock=lambda: 0.0,
    )
    assert status == "unsupported_version"
    assert probed == [1], "an unsupported server never becomes supported by waiting"
    assert slept == []


# ---------------------------------------------------------------- 7. serve refuses to start


def _free_port() -> int:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]
    finally:
        probe.close()


class _TooOldRepository:
    """A repository whose first statement is refused: the server answered and is too old."""

    uri = "bolt://old-server.invalid:7687"
    database = "version_refusal"

    def __init__(self) -> None:
        self.closes = 0

    def execute(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        raise Neo4jServerTooOld("5.26.35")

    def close(self) -> None:
        self.closes += 1


def test_serve_stops_when_the_embedding_preflight_refuses_an_old_server(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _TooOldRepository()
    started: list[bool] = []

    def _must_not_start(*args: Any, **kwargs: Any) -> None:
        started.append(True)
        raise AssertionError("uvicorn must not start on an unsupported Neo4j server")

    settings = MemorySettings(graph_backend="neo4j")
    monkeypatch.setattr("menhir.env_file.load_menhir_env", lambda: None)
    monkeypatch.setattr(MemorySettings, "from_env", staticmethod(lambda: settings))
    monkeypatch.setattr(serve_ops_module, "configure_logging", lambda: None)
    monkeypatch.setattr("menhir.config.settings.assert_bind_safe", lambda *args, **kwargs: None)
    monkeypatch.setattr("menhir.api.server.create_app", lambda **kwargs: object())
    monkeypatch.setattr("menhir.infrastructure.graph_backend.open_graph_store", lambda _settings: repo)
    monkeypatch.setattr(serve_ops_module, "_run_uvicorn", _must_not_start)

    with pytest.raises(SystemExit) as exit_info:
        serve_ops_module.serve(host="127.0.0.1", port=_free_port())

    assert exit_info.value.code == serve_ops_module.EXIT_NEO4J_UNSUPPORTED
    stderr = capsys.readouterr().err
    assert "menhir serve:" in stderr
    assert "5.26.35" in stderr
    assert "Moving from Neo4j 5" in stderr
    assert started == []
    assert repo.closes == 1


# ---------------------------------------------------------------- 8. source guard


_SRC_ROOT = Path(__file__).resolve().parents[2] / "src"
_VERSION_MODULE = "menhir.infrastructure.neo4j_version"
_VERSION_FILE = "menhir/infrastructure/neo4j_version.py"
_GRAPHITI_SUBCLASS_FILE = "menhir/infrastructure/neo4j_backend/__init__.py"
_EXPECTED_CONSTRUCTING_FILES = {
    "menhir/infrastructure/neo4j.py",
    "menhir/infrastructure/neo4j_backend/__init__.py",
}
_DRIVER_CONSTRUCTION = re.compile(r"(?:Async)?GraphDatabase\.driver\(|Neo4jDriver\(")

_FSTRING_START = getattr(tokenize, "FSTRING_START", -1)
_FSTRING_MIDDLE = getattr(tokenize, "FSTRING_MIDDLE", -1)
_FSTRING_END = getattr(tokenize, "FSTRING_END", -1)


def _blank_span(characters: list[str], offsets: list[int], start: tuple[int, int], end: tuple[int, int]) -> None:
    first = offsets[start[0] - 1] + start[1]
    last = offsets[end[0] - 1] + end[1]
    for index in range(first, last):
        if characters[index] not in "\r\n":
            characters[index] = " "


def _code_only(text: str) -> str:
    """*text* with comments and string literals (docstrings included) blanked out."""
    characters = list(text)
    offsets = [0]
    for line in text.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    fstring_depth = 0
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        blank = token.type in (tokenize.COMMENT, tokenize.STRING)
        if token.type == _FSTRING_START:
            fstring_depth += 1
            blank = True
        elif token.type == _FSTRING_END:
            blank = True
            fstring_depth -= 1
        elif fstring_depth or token.type == _FSTRING_MIDDLE:
            blank = True
        if blank:
            _blank_span(characters, offsets, token.start, token.end)
    return "".join(characters)


def _imports_version_guard(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == _VERSION_MODULE:
            return True
        if isinstance(node, ast.Import) and any(alias.name == _VERSION_MODULE for alias in node.names):
            return True
    return False


def test_every_driver_construction_is_behind_the_version_guard() -> None:
    constructing: set[str] = set()
    offenders: list[str] = []
    for path in sorted(_SRC_ROOT.rglob("*.py")):
        relative = path.relative_to(_SRC_ROOT).as_posix()
        for number, line in enumerate(_code_only(path.read_text(encoding="utf-8")).splitlines(), start=1):
            if line.lstrip().startswith("class ") or not _DRIVER_CONSTRUCTION.search(line):
                continue
            constructing.add(relative)
            if relative in (_VERSION_FILE, _GRAPHITI_SUBCLASS_FILE):
                continue
            if not _imports_version_guard(path):
                offenders.append(f"{relative}:{number}: {line.strip()}")

    assert not offenders, (
        f"these files construct a Neo4j driver without importing {_VERSION_MODULE}:\n"
        + "\n".join(offenders)
    )
    assert constructing == _EXPECTED_CONSTRUCTING_FILES
