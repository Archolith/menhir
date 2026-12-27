"""Shared guard, logger, and conflict type for the view-write modules.

Part of menhir.infrastructure.view_write_repository; re-exported by that facade.
"""

from __future__ import annotations

import logging
from typing import Any

from menhir.infrastructure.erasure_fence_cypher import fence_idle_cypher
from menhir.infrastructure.publish_fence import NEW_TEXT, CopyFenced, NewText, read_gate_fence

try:  # neo4j is a hard runtime dep; guard the import so unit imports without the driver still load.
    from neo4j.exceptions import ConstraintError as _Neo4jConstraintError
except Exception:  # pragma: no cover - driver always present in the running service
    _Neo4jConstraintError = ()  # type: ignore[assignment]


logger = logging.getLogger("menhir.infrastructure.view_write_repository")


_LOST_UPDATE_PREFIX = "View write refused: LOST UPDATE"


#: ADR 0028. Goes right after the statement has taken the fence lock on ``f``: no erase is listed,
#: and, for text read from memory, the namespace epoch is still the one the text was read at.
#: ``$read_epoch`` is null only for new text (see :func:`read_epoch_param`).
VIEW_COPY_FENCE_WHERE = (
    f"WHERE {fence_idle_cypher('f')} "
    "AND ($read_epoch IS NULL OR coalesce(f.erasure_epoch, 0) = $read_epoch)"
)


def read_epoch_param(read_epoch: int | NewText) -> int | None:
    """The ``$read_epoch`` parameter of a View write: an epoch, or null for ``NEW_TEXT`` only."""
    if read_epoch is NEW_TEXT:
        return None
    if type(read_epoch) is not int:  # bool is an int subclass and is not an epoch
        raise TypeError(f"read_epoch must be an int epoch or NEW_TEXT, got {read_epoch!r}")
    return read_epoch


def raise_if_copy_fenced(neo4j: object, namespace_key: str, epoch: int | None) -> None:
    """Name the fence as the reason of a refused View write; return when it is not."""
    gate = read_gate_fence(neo4j, namespace_key)
    if gate.erasing_ops:
        raise CopyFenced("erasing_ops")
    if epoch is not None and gate.epoch != epoch:
        raise CopyFenced("epoch_moved")


class ViewWriteConflict(ValueError):
    """The version this write was based on is no longer current (#604): a concurrent writer
    superseded it, or it was retired.

    No View node was created or changed; the namespace fence's lock stamp was. A caller whose
    write is append-shaped can retry, re-reading the current version. A ``ValueError`` so
    existing ``except ValueError`` callers still see it.
    """
