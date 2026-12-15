"""Binding host for a remote (client-pushed) checkout.

Standard library only, so the scanner wheel can ship it (``scanner/hatch_build.py``); the
server-side binding module re-exports these names.
"""

from __future__ import annotations

import re

__all__ = ["REMOTE_HOST_PREFIX", "remote_host"]

#: Prefix of every binding host that belongs to a remote (client-pushed) checkout.
REMOTE_HOST_PREFIX = "remote:"
_REMOTE_LABEL = re.compile(r"[a-z0-9][a-z0-9.-]{0,63}")


def remote_host(label: str) -> str:
    """The binding host for a remote checkout labelled *label*: ``"remote:" + label``.

    A hostname cannot contain ``:``, so a remote host value can never equal a server host
    (``binding_host``). That is what keeps a client's root text from ever matching a
    server-local binding, even when the two paths are identical.
    """
    if not isinstance(label, str) or not _REMOTE_LABEL.fullmatch(label):
        raise ValueError(
            f"Invalid remote host label {label!r}: it must match ^[a-z0-9][a-z0-9.-]{{0,63}}$ "
            "(lowercase letters, digits, '.' and '-', 1-64 characters, no ':' or spaces)."
        )
    return REMOTE_HOST_PREFIX + label
