"""A Neo4j server older than 2026.11 is refused before any statement is sent.

Every driver reads the server's version from each new connection's handshake and raises
``Neo4jServerTooOld`` (or, in preflight, reports ``unsupported_version``) without touching the
database. These tests cover that refusal on each path -- the sync repository, the Graphiti
async driver, ``menhir up``/preflight, and ``menhir serve`` -- and finish with a source guard:
a new driver construction cannot appear without calling the version guard.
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
from unittest.mock import AsyncMock, MagicMock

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


# ---------------------------------------------------------------- fake Bolt connections


class _Servers:
    """What answers behind the address: one agent (or error) per new connection, last one repeats.

    The drivers and their pools are the real ones. Only the network step is replaced.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *answers: str | Exception | None) -> None:
        self._answers = list(answers)
        self.sync: list[MagicMock] = []
        self.asynchronous: list[AsyncMock] = []

        def _open(*args: object, **kwargs: object) -> MagicMock:
            connection = MagicMock()
            connection.server_info = SimpleNamespace(agent=self._next())
            self.sync.append(connection)
            return connection

        async def _open_async(*args: object, **kwargs: object) -> AsyncMock:
            connection = AsyncMock()
            connection.server_info = SimpleNamespace(agent=self._next())
            self.asynchronous.append(connection)
            return connection

        monkeypatch.setattr("neo4j._sync.io._pool.Bolt.open", _open)
        monkeypatch.setattr("neo4j._async.io._pool.AsyncBolt.open", _open_async)

    def _next(self) -> str | None:
        answer = self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _assert_only_closed(connection: MagicMock | AsyncMock) -> None:
    """Nothing but ``close`` was called on a refused connection."""
    assert [name for name, _, _ in connection.mock_calls] == ["close"]


def _repository() -> Neo4jRepository:
    return Neo4jRepository(uri="bolt://localhost:7687", database="neo4j", user="neo4j", password="pw")


# ---------------------------------------------------------------- 2. repository refuses


def test_repository_refuses_an_old_server_before_running_any_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servers = _Servers(monkeypatch, "Neo4j/5.26.35")
    repo = _repository()

    with pytest.raises(Neo4jServerTooOld):
        repo.execute("RETURN 1")
    with pytest.raises(Neo4jServerTooOld):
        repo.execute_write(lambda tx: tx.execute("X"))

    assert len(servers.sync) == 2, "a refusal is not retried"
    for connection in servers.sync:
        _assert_only_closed(connection)


# ---------------------------------------------------------------- 3. connection failure vs version


def test_connection_failure_keeps_its_own_error_then_an_old_server_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _Servers(monkeypatch, ServiceUnavailable("Connection refused"), "Neo4j/5.26.35")
    driver = _repository()._get_driver()

    with pytest.raises(ServiceUnavailable):
        driver.verify_connectivity()
    with pytest.raises(Neo4jServerTooOld, match="5.26.35"):
        driver.verify_connectivity()


# ---------------------------------------------------------------- 4. the server is replaced


def test_repository_checks_every_new_connection_not_only_the_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servers = _Servers(monkeypatch, "Neo4j/2026.11.0", "Neo4j/5.26.35", "Neo4j/2026.11.0")
    pool = _repository()._get_driver()._pool

    assert pool.opener("address", None, None) is servers.sync[0]
    with pytest.raises(Neo4jServerTooOld):
        pool.opener("address", None, None)
    assert pool.opener("address", None, None) is servers.sync[2]

    servers.sync[0].close.assert_not_called()
    _assert_only_closed(servers.sync[1])


# ---------------------------------------------------------------- 5. Graphiti async driver

_STORE = SimpleNamespace(
    uri="bolt://localhost:7687",
    user="neo4j",
    password="pw",
    database="neo4j",
)


def test_graphiti_driver_refuses_an_old_server_on_every_statement_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servers = _Servers(monkeypatch, "Neo4j/5.26.35")

    async def _statement(tx: Any) -> None:
        await tx.run("RETURN 4 AS ok")

    async def _scenario() -> None:
        driver = Neo4jBackend(_STORE).build_graphiti_driver()
        assert driver._init_task is not None, "the constructor schedules an index build"
        with pytest.raises(Neo4jServerTooOld):
            await driver._init_task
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
        with pytest.raises(Neo4jServerTooOld):
            async with driver.session() as session:
                await session.execute_write(_statement)

    asyncio.run(_scenario())

    assert len(servers.asynchronous) >= 6
    for connection in servers.asynchronous:
        _assert_only_closed(connection)


def test_graphiti_driver_checks_every_new_connection_not_only_the_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servers = _Servers(monkeypatch, "Neo4j/2026.11.0", "Neo4j/5.26.35")
    pool = Neo4jBackend(_STORE).build_graphiti_driver().client._pool

    async def _scenario() -> None:
        assert await pool.opener("address", None, None) is servers.asynchronous[0]
        with pytest.raises(Neo4jServerTooOld):
            await pool.opener("address", None, None)

    asyncio.run(_scenario())

    servers.asynchronous[0].close.assert_not_called()
    _assert_only_closed(servers.asynchronous[1])


# ---------------------------------------------------------------- 6. preflight, tier report, wait


def test_probe_neo4j_reports_unsupported_version_and_records_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servers = _Servers(monkeypatch, "Neo4j/5.26.35")

    status = rp.probe_neo4j("bolt://localhost:7687", "neo4j", "pw")

    assert status == "unsupported_version"
    detail = rp.last_neo4j_detail()
    assert "5.26.35" in detail
    assert "2026.11.0" in detail
    assert "Moving from Neo4j 5" in detail
    assert len(servers.sync) == 1
    _assert_only_closed(servers.sync[0])


def test_preflight_reports_the_refusal_and_up_does_not_wait_for_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = MemorySettings(
        graph_backend="neo4j",
        graphiti_provider="local",
        local_llm_chat_model="m",
        local_llm_embed_model="e",
    )
    _Servers(monkeypatch, "Neo4j/5.26.35")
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


def _calls_version_guard(path: Path) -> bool:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in ("guard_connections", "guard_connections_async")
        for node in ast.walk(tree)
    )


def test_every_driver_construction_is_behind_the_version_guard() -> None:
    constructing: set[str] = set()
    offenders: list[str] = []
    for path in sorted(_SRC_ROOT.rglob("*.py")):
        relative = path.relative_to(_SRC_ROOT).as_posix()
        for number, line in enumerate(_code_only(path.read_text(encoding="utf-8")).splitlines(), start=1):
            if line.lstrip().startswith("class ") or not _DRIVER_CONSTRUCTION.search(line):
                continue
            constructing.add(relative)
            if not _calls_version_guard(path):
                offenders.append(f"{relative}:{number}: {line.strip()}")

    assert not offenders, (
        "these files construct a Neo4j driver without calling guard_connections:\n"
        + "\n".join(offenders)
    )
    assert constructing == _EXPECTED_CONSTRUCTING_FILES
