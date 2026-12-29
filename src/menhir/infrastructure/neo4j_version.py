"""Refuse a Neo4j server older than the supported minimum before any statement is sent.

The version is the server's own, read from the driver handshake (``get_server_info().agent``,
e.g. ``Neo4j/2026.11.0``). Every place that opens a Neo4j driver calls one of the two
``require_*`` functions below before its first statement. A connection failure is not a version
failure: the driver's own exception propagates unchanged.
"""

from __future__ import annotations

import re
from typing import Any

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
            f"Neo4j {found}"
            if readable
            else f"a server whose version could not be read (reported {found!r})"
        )
        super().__init__(
            f"Menhir needs Neo4j {_MIN_TEXT} or newer; this server is {shown}. "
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


def require_supported_server(driver: Any) -> None:
    """Read the server version over ``driver`` (handshake only, no Cypher) and check it."""
    check_server_agent(getattr(driver.get_server_info(), "agent", None))


async def require_supported_server_async(driver: Any) -> None:
    """Async twin of :func:`require_supported_server` for the async driver."""
    check_server_agent(getattr(await driver.get_server_info(), "agent", None))
