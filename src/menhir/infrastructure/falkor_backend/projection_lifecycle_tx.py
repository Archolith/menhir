"""Transaction adapter and retained-version helpers for Falkor projection lifecycle.

Part of menhir.infrastructure.falkor_backend.projection_lifecycle; re-exported by that facade.
"""

from __future__ import annotations

from typing import Any, NoReturn
from menhir.infrastructure.falkor_atomic import FalkorAtomicWriteUnsupported, FalkorWritePlan
from menhir.infrastructure.graph_tx_types import GraphExecutor
from menhir.infrastructure.falkor_backend.projection_lifecycle_core import (
    _CYPHER_LITERAL_OR_COMMENT_RE, _CYPHER_WRITE_RE,
)

def _strip_cypher_literals_and_comments(query: str) -> str:
    return _CYPHER_LITERAL_OR_COMMENT_RE.sub(" ", query)


class FalkorTxAdapter:
    """Write-plan adapter for FalkorProjectionLifecycleRepository.commit().

    Supports two modes, both failing closed before dispatching uncertified writes:
    - Read-only callbacks (legacy tests/no-op materializers) may issue reads via ``execute``
      as long as they never stage a write.
    - Writing materializers declare reads via ``snapshot(query, order_by=...)`` and stage
      blind writes via ``execute`` / ``add_step``. Everything is composed with the
      certification receipt into ONE native Falkor command at commit time.
    """

    _is_falkor_write_plan = True

    def __init__(self, repo: GraphExecutor) -> None:
        self._repo = repo
        self.plan = FalkorWritePlan(reader=self._read)
        self._unguarded_read = False

    def _read(self, query: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return self._repo.execute(query, params=params)

    @property
    def has_staged_writes(self) -> bool:
        return bool(self.plan.steps)

    def snapshot(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        *,
        order_by: tuple[str, ...] | list[str],
    ) -> list[dict[str, Any]]:
        return self.plan.snapshot(query, params, order_by=order_by)

    def add_step(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        *,
        count_expression: str = "1",
        required: int | None = None,
    ) -> None:
        if self._unguarded_read:
            raise FalkorAtomicWriteUnsupported(
                "cannot stage writes after an unguarded read; use snapshot(query, order_by=...)"
            )
        self.plan.add_step(query, params, count_expression=count_expression, required=required)

    def execute(
        self, query: str, params: dict[str, Any] | None = None, **_: object
    ) -> object:
        if _CYPHER_WRITE_RE.search(_strip_cypher_literals_and_comments(query or "")):
            if self._unguarded_read:
                raise FalkorAtomicWriteUnsupported(
                    "cannot stage writes after an unguarded read; use snapshot(query, order_by=...)"
                )
            return self.plan.execute(query, params)
        if self.plan.steps:
            raise FalkorAtomicWriteUnsupported(
                "cannot issue a read via execute after staging writes; declare reads with "
                "snapshot(query, order_by=...) before writing"
            )
        self._unguarded_read = True
        return self._repo.execute(query, params=params)


class _DeferredWorkToken:
    """Work queued inside a composed atomic write, whose generation is assigned server-side.

    Reading it would mean inventing a generation the client never observed, so every
    attribute access fails closed instead.
    """

    __slots__ = ()

    def __getattr__(self, name: str) -> NoReturn:
        raise NotImplementedError(
            f"projection work token attribute {name!r} is unavailable: work queued inside a "
            "composed Falkor atomic write has no client-side generation. Queue through "
            "dirty_targets when the token is needed."
        )


def _require_retained_version(below_version: object) -> None:
    if not isinstance(below_version, int) or isinstance(below_version, bool) or below_version < 2:
        raise ValueError("below_version must be an integer >= 2")
