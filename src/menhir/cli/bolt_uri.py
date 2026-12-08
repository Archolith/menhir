"""Validation of direct Bolt snapshot URIs."""

from __future__ import annotations

from urllib.parse import urlsplit

import typer


def require_direct_bolt_uri(snapshot_uri: str) -> None:
    """A snapshot is named by an explicit Bolt URI, never the configured default."""
    try:
        uri = urlsplit(snapshot_uri)
        valid = (
            uri.scheme in {"bolt", "bolt+s", "bolt+ssc"}
            and uri.hostname
            and uri.port
            and uri.username is None
            and uri.path in {"", "/"}
            and not uri.query
            and not uri.fragment
        )
    except ValueError:
        valid = False
    if not valid:
        raise typer.BadParameter(
            "use a direct Bolt URI with an explicit port and separate credentials",
            param_hint="snapshot_uri",
        )
