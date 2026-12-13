"""Shared guard, logger, and conflict type for the view-write modules.

Part of menhir.infrastructure.view_write_repository; re-exported by that facade.
"""

from __future__ import annotations

import logging

try:  # neo4j is a hard runtime dep; guard the import so unit imports without the driver still load.
    from neo4j.exceptions import ConstraintError as _Neo4jConstraintError
except Exception:  # pragma: no cover - driver always present in the running service
    _Neo4jConstraintError = ()  # type: ignore[assignment]


logger = logging.getLogger("menhir.infrastructure.view_write_repository")


_LOST_UPDATE_PREFIX = "View write refused: LOST UPDATE"


class ViewWriteConflict(ValueError):
    """The version this write was based on is no longer current (#604): a concurrent writer
    superseded it, or it was retired.

    No View node was created or changed; the namespace fence's lock stamp was. A caller whose
    write is append-shaped can retry, re-reading the current version. A ``ValueError`` so
    existing ``except ValueError`` callers still see it.
    """
