"""Refuse a Neo4j server older than the supported minimum before any statement is sent.

The version is the server's own, read from each connection's handshake (``server_info.agent``,
e.g. ``Neo4j/2026.11.0``). Every place that creates a Neo4j driver passes it to one of the two
``guard_*`` functions below. The check is per connection, not per driver: the server behind an
address can be replaced while Menhir runs, and the driver then reconnects and retries on its own.
A connection failure is not a version failure: the driver's own exception propagates unchanged.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from neo4j import AsyncDriver, Driver

MIN_NEO4J_VERSION: tuple[int, int] = (2026, 11)
_MIN_TEXT = "2026.11.0"
_DOCS_URL = "https://github.com/Archolith/menhir/blob/main/docs/post-install.md#moving-from-neo4j-5"
_AGENT = re.compile(r"^\s*Neo4j/(\d+)(?:\.(\d+))?", re.IGNORECASE)


class Neo4jServerTooOld(RuntimeError):
    """The server is older than ``MIN_NEO4J_VERSION``, or its version could not be read."""

    def __init__(self, found: str | None, *, readable: bool = True) -> None:
        self.found = found
        self.readable = readable
        shown = (
            f"this server is Neo4j {found}"
            if readable
            else f"this server's version could not be read (reported {found!r})"
        )
        super().__init__(
            f"Menhir needs Neo4j {_MIN_TEXT} or newer; {shown}. "
            "Menhir changed nothing in the database. "
            "Upgrade Neo4j first: see docs/post-install.md, 'Moving from Neo4j 5' "
            f"({_DOCS_URL})."
        )


def check_server_agent(agent: object) -> None:
    """Raise ``Neo4jServerTooOld`` unless ``agent`` names a Neo4j at or above the minimum."""
    text = agent if isinstance(agent, str) else ""
    match = _AGENT.match(text)
    if match is None:
        raise Neo4jServerTooOld(text, readable=False)
    version = (int(match.group(1)), int(match.group(2) or 0))
    if version < MIN_NEO4J_VERSION:
        raise Neo4jServerTooOld(text.split("/", 1)[1].strip())


def guard_connections(driver: Driver) -> None:
    """Make ``driver`` refuse every connection to an unsupported server, before any statement.

    Wraps the pool's connection opener, which is private to the driver package; without it this
    raises instead of leaving the driver unguarded.
    """
    pool = driver._pool  # noqa: SLF001 - the driver has no public per-connection hook
    open_connection = pool.opener

    def opener(address: object, auth_manager: object, deadline: object) -> object:
        connection = open_connection(address, auth_manager, deadline)
        try:
            check_server_agent(connection.server_info.agent)
        except BaseException:
            connection.close()
            raise
        return connection

    pool.opener = opener


def guard_connections_async(driver: AsyncDriver) -> None:
    """Async twin of :func:`guard_connections`."""
    pool = driver._pool  # noqa: SLF001 - the driver has no public per-connection hook
    open_connection = pool.opener

    async def opener(address: object, auth_manager: object, deadline: object) -> object:
        connection = await open_connection(address, auth_manager, deadline)
        try:
            check_server_agent(connection.server_info.agent)
        except BaseException:
            await connection.close()
            raise
        return connection

    pool.opener = opener
