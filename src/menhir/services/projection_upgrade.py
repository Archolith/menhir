"""Publish registered projection definitions at startup and resolve work retained across versions.

When a definition's version goes up, pending generations at the older version are retained
for review (#725 D5). An extension resolves them through ``on_retained_work``: ``"migrate"``
requeues the exact generation under the new version, ``"retire"`` queues removal of its
target, and ``None`` leaves it pending for an operator. Nothing here materializes; the
definition's regular scoped worker finishes whatever this queues.

A host whose installed version is older than the shared current one publishes nothing and
resolves nothing: its lane reads only work at its own version, so it idles until upgraded.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

from menhir.domain.projection import ProjectionDefinition
from menhir.domain.projection_lifecycle import (
    ProjectionDefinitionPublication,
    ProjectionLifecycleCorruptionError,
    ProjectionWorkToken,
    StaleProjectionDefinitionError,
    StaleProjectionWorkError,
)
from menhir.services.projection_reconciliation import ProjectionWorkerRegistration

logger = logging.getLogger(__name__)

RETAINED_WORK_ACTIONS = frozenset({"migrate", "retire"})
_PAGE = 100
_SUPERSEDED = "superseded"


class ProjectionUpgradeQueue(Protocol):
    def activate(self) -> None: ...

    def publish_definition(
        self, definition: ProjectionDefinition, *, semantic_hash: str,
    ) -> ProjectionDefinitionPublication: ...

    def retained_work(
        self, *, definition_id: str, below_version: int, after_work_key: str = "", limit: int = 100,
    ) -> tuple[ProjectionWorkToken, ...]: ...

    def migrate_retained_work(
        self, definition: ProjectionDefinition, token: ProjectionWorkToken, *, reason: str,
    ) -> ProjectionWorkToken: ...

    def retire_retained_work(
        self, definition: ProjectionDefinition, token: ProjectionWorkToken, *, reason: str,
    ) -> ProjectionWorkToken: ...


@dataclass(frozen=True)
class ProjectionUpgradeReport:
    """What startup did for one registered definition."""

    definition_id: str
    installed_version: int
    published: bool
    migrated: int = 0
    retired: int = 0
    held: int = 0
    concurrent: int = 0
    failed: int = 0
    note: str = ""


def prepare_projection_definitions(
    queue: ProjectionUpgradeQueue, registrations: Iterable[ProjectionWorkerRegistration],
) -> tuple[ProjectionUpgradeReport, ...]:
    """Publish each self-publishing registration, then resolve its retained older work.

    Raises ``ProjectionLifecycleCorruptionError`` when a definition's semantic hash changed
    without a version bump: that is an authoring error, and running the lane would certify
    Views under a definition the graph does not record.
    """
    publishing = tuple(item for item in registrations if item.semantic_hash is not None)
    if not publishing:
        return ()
    queue.activate()
    return tuple(_prepare_one(queue, item) for item in publishing)


def _prepare_one(queue: ProjectionUpgradeQueue, item: ProjectionWorkerRegistration) -> ProjectionUpgradeReport:
    definition = item.definition
    assert item.semantic_hash is not None
    try:
        queue.publish_definition(definition, semantic_hash=item.semantic_hash)
    except StaleProjectionDefinitionError as exc:
        logger.warning(
            "Projection %s: this host installs version %s, older than the shared definition (%s). "
            "Its lane stays idle until the host is upgraded.",
            definition.definition_id, definition.version, exc,
        )
        return ProjectionUpgradeReport(
            definition.definition_id, definition.version, published=False, note="older_than_shared",
        )
    report = _resolve_retained(queue, item) if definition.version > 1 else ProjectionUpgradeReport(
        definition.definition_id, definition.version, published=True,
    )
    if report.migrated or report.retired or report.held or report.failed or report.concurrent:
        logger.info(
            "Projection %s v%s retained work: migrated=%s retired=%s held_for_review=%s "
            "resolved_elsewhere=%s failed=%s",
            definition.definition_id, definition.version, report.migrated, report.retired,
            report.held, report.concurrent, report.failed,
        )
    return report


def _resolve_retained(queue: ProjectionUpgradeQueue, item: ProjectionWorkerRegistration) -> ProjectionUpgradeReport:
    definition = item.definition
    counts = {"migrate": 0, "retire": 0, "held": 0, "concurrent": 0, "failed": 0}
    note = ""
    after = ""
    while True:
        try:
            page = queue.retained_work(
                definition_id=definition.definition_id, below_version=definition.version,
                after_work_key=after, limit=_PAGE,
            )
        except ProjectionLifecycleCorruptionError:
            logger.exception(
                "Projection %s: retained work could not be read; the rest stays pending for review",
                definition.definition_id,
            )
            counts["failed"] += 1
            note = "retained_read_failed"
            break
        superseded = False
        for token in page:
            outcome = _resolve_token(queue, item, token)
            if outcome == _SUPERSEDED:
                # A newer version is now shared-current: this host's version can no longer
                # migrate or retire anything, so stop asking the policy about the rest.
                counts["concurrent"] += 1
                note = "superseded_during_startup"
                superseded = True
                break
            counts[outcome] += 1
        if superseded or len(page) < _PAGE:
            break
        after = page[-1].work_key
    return ProjectionUpgradeReport(
        definition.definition_id, definition.version, published=True,
        migrated=counts["migrate"], retired=counts["retire"], held=counts["held"],
        concurrent=counts["concurrent"], failed=counts["failed"], note=note,
    )


def _resolve_token(
    queue: ProjectionUpgradeQueue, item: ProjectionWorkerRegistration, token: ProjectionWorkToken,
) -> str:
    if item.on_retained_work is None:
        return "held"
    try:
        action = item.on_retained_work(token)
    except Exception:
        logger.exception(
            "Projection %s: on_retained_work raised for %s; leaving it pending for review",
            token.definition_id, token.work_key,
        )
        return "failed"
    if action is None:
        return "held"
    # isinstance first: a list or dict answer is unhashable, and the membership test would raise
    # TypeError out of scheduler start instead of leaving that one item for review.
    if not isinstance(action, str) or action not in RETAINED_WORK_ACTIONS:
        logger.error(
            "Projection %s: on_retained_work returned %r for %s (expected 'migrate', 'retire' or None); "
            "leaving it pending for review",
            token.definition_id, action, token.work_key,
        )
        return "failed"
    resolve = queue.migrate_retained_work if action == "migrate" else queue.retire_retained_work
    try:
        resolve(item.definition, token, reason=f"extension_upgrade_{action}")
    except StaleProjectionWorkError:
        return "concurrent"
    except StaleProjectionDefinitionError:
        logger.warning(
            "Projection %s: a newer definition was published during startup; leaving %s and the "
            "rest of this host's retained work for that host",
            token.definition_id, token.work_key,
        )
        return _SUPERSEDED
    return action
