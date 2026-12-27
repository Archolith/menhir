"""Repository identity: the key two checkouts of one repository share.

A repository is identified by its normalized remote, not by a directory. Several checkouts (the
primary clone and each linked worktree) record the same remote and so share one key, while each
stays its own project with its own identity binding. Nothing here links projects to each other
through an ad-hoc parent id; callers compare keys.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

__all__ = ["remote_key"]


def remote_key(url: str) -> str:
    """Repository identity as Beacon compares it: host (+ non-default port) + path, no scheme,
    no ``.git``, lowercase. Mirrors ``beacon.main._normalize_repository`` so a lookup agrees
    with Beacon's own freshness check."""
    text = url.strip()
    if not text:
        return ""
    scp = re.match(r"^[\w.-]+@([^:/]+):(.+)$", text)
    if scp:
        # `git@host:/org/repo` is an scp path with a leading slash; `ssh://host//org/repo` would
        # key as `host//org/repo` and never match the same repository spelled without it.
        text = f"ssh://{scp.group(1)}/{scp.group(2).lstrip('/')}"
    parts = urlsplit(text)
    path = parts.path.rstrip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    try:
        port_number = parts.port
    except ValueError:
        return ""
    port = f":{port_number}" if port_number and port_number not in (22, 80, 443) else ""
    return f"{(parts.hostname or '').lower()}{port}{path.lower()}"
