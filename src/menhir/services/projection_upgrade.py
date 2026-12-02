"""Publish registered projection definitions at startup and resolve work retained across versions.

When a definition's version goes up, pending generations at the older version are retained
for review (#725 D5). An extension resolves them through ``on_retained_work``: ``"migrate"``
requeues the exact generation under the new version, ``"retire"`` queues removal of its
target, and ``None`` leaves it pending for an operator. Nothing here materializes; the
definition's regular scoped worker finishes whatever this queues.

Startup only publishes (``publish_projection_definitions``), one write per definition.
Asking the policy about retained work is the job of a ``RetainedWorkResolver``, which the
definition's scheduler lane runs in time slices after the lane has started. A large backlog
or a slow policy therefore never delays scheduler start, and a stopping lane stops the pass
between items (#1145). Lanes never read retained work, so nothing waits on the pass.

A host whose installed version is older than the shared current one publishes nothing and
resolves nothing: its lane reads only work at its own version, so it idles until upgraded.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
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
#: Consecutive unreadable pages before the pass gives up. A read that hits the scan budget has
#: already quarantined what it scanned, so retrying makes progress.
_MAX_READ_FAILURES = 5

#: Report states. ``running``: retained work is still to be asked about; ``stopped``: the lane
#: stopped mid-pass and the pass resumes where it left off; ``done``: finished (see ``note``).
RUNNING, STOPPED, DONE = "running", "stopped", "done"


class ProjectionUpgradeQueue(Protocol):
    def activate(self) -> None: ...

    def publish_definition(
        self, definition: ProjectionDefinition, *, semantic_hash: str,
    ) -> ProjectionDefinitionPublication: ...

    def retained_work(
        self, *, definition_id: str, below_version: int, after_work_key: str = "", limit: int = 100,
    ) -> tuple[ProjectionWorkToken, ...]: ...

    def retained_count(self, *, definition_id: str, below_version: int) -> int: ...

    def migrate_retained_work(
        self, definition: ProjectionDefinition, token: ProjectionWorkToken, *, reason: str,
    ) -> ProjectionWorkToken: ...

    def retire_retained_work(
        self, definition: ProjectionDefinition, token: ProjectionWorkToken, *, reason: str,
    ) -> ProjectionWorkToken: ...


@dataclass(frozen=True)
class ProjectionUpgradeReport:
    """What publication and the retained-work pass did for one registered definition."""

    definition_id: str
    installed_version: int
    published: bool
    migrated: int = 0
    retired: int = 0
    held: int = 0
    concurrent: int = 0
    failed: int = 0
    note: str = ""
    state: str = DONE

    def as_dict(self) -> dict[str, object]:
        return {
            "definition_id": self.definition_id, "installed_version": self.installed_version,
            "published": self.published, "state": self.state, "migrated": self.migrated,
            "retired": self.retired, "held": self.held, "concurrent": self.concurrent,
            "failed": self.failed, "note": self.note,
        }


ProgressCallback = Callable[[ProjectionUpgradeReport], None]


def publish_projection_definitions(
    queue: ProjectionUpgradeQueue, registrations: Iterable[ProjectionWorkerRegistration],
) -> tuple[ProjectionUpgradeReport, ...]:
    """Publish each self-publishing registration, one report each; resolves nothing.

    A published report above version 1 is ``running``: its retained work is still to be asked
    about. Raises ``ProjectionLifecycleCorruptionError`` when a definition's semantic hash
    changed without a version bump: that is an authoring error, and running the lane would
    certify Views under a definition the graph does not record.
    """
    publishing = tuple(item for item in registrations if item.semantic_hash is not None)
    if not publishing:
        return ()
    queue.activate()
    return tuple(_publish_one(queue, item) for item in publishing)


def prepare_projection_definitions(
    queue: ProjectionUpgradeQueue, registrations: Iterable[ProjectionWorkerRegistration],
) -> tuple[ProjectionUpgradeReport, ...]:
    """Publish, then resolve all retained work in one blocking pass. For tools and tests.

    The runtime does not call this: it publishes at startup and leaves the retained-work pass
    to each lane's ``RetainedWorkResolver``.
    """
    registrations = tuple(registrations)
    by_id = {item.definition.definition_id: item for item in registrations}
    return tuple(
        RetainedWorkResolver(queue, by_id[report.definition_id], published=report).run()
        if report.state == RUNNING else report
        for report in publish_projection_definitions(queue, registrations)
    )


def _publish_one(queue: ProjectionUpgradeQueue, item: ProjectionWorkerRegistration) -> ProjectionUpgradeReport:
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
    return ProjectionUpgradeReport(
        definition.definition_id, definition.version, published=True,
        state=RUNNING if definition.version > 1 else DONE,
    )


class RetainedWorkResolver:
    """Ask one definition's policy about its retained work, resumably, in slices (#1145).

    ``run`` works until the pass finishes, ``should_stop()`` turns true, or ``budget_s``
    runs out, checking between items, and keeps its place for the next call: this resolver
    does not ask again about items it has already left held. Only one ``run`` works at a time:
    a call made while another is still running (a lane's thread can outlive its abandoned job)
    returns the current report and does nothing. An unreadable page is retried, up to
    ``_MAX_READ_FAILURES`` times in a row, before the pass ends with ``retained_read_failed``. ``on_progress`` receives the
    report after every full page and whenever the pass ends or pauses; a failure there is
    logged and never stops the pass. Without a policy the pass is one count query, and
    everything stays held. Repository errors other than a corrupt read propagate, and the
    next ``run`` resumes after the last item that was handled.
    """

    def __init__(
        self,
        queue: ProjectionUpgradeQueue,
        registration: ProjectionWorkerRegistration,
        *,
        published: ProjectionUpgradeReport | None = None,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        definition = registration.definition
        self._queue = queue
        self._registration = registration
        self._on_progress = on_progress
        self._after = ""
        self._read_failures = 0
        self._lock = threading.Lock()
        self._report = published or ProjectionUpgradeReport(
            definition.definition_id, definition.version, published=True,
            state=RUNNING if definition.version > 1 else DONE,
        )

    @property
    def definition_id(self) -> str:
        return self._report.definition_id

    @property
    def report(self) -> ProjectionUpgradeReport:
        return self._report

    @property
    def done(self) -> bool:
        return self._report.state == DONE

    def run(
        self, *, should_stop: Callable[[], bool] = lambda: False, budget_s: float | None = None,
    ) -> ProjectionUpgradeReport:
        if self.done or not self._lock.acquire(blocking=False):
            return self._report
        try:
            return self._run(should_stop, budget_s)
        finally:
            self._lock.release()

    def _run(self, should_stop: Callable[[], bool], budget_s: float | None) -> ProjectionUpgradeReport:
        deadline = None if budget_s is None else time.monotonic() + budget_s
        definition = self._registration.definition
        self._report = replace(self._report, state=RUNNING)
        if self._registration.on_retained_work is None:
            held = self._queue.retained_count(
                definition_id=definition.definition_id, below_version=definition.version,
            )
            return self._finish(held=held)
        while True:
            try:
                page = self._queue.retained_work(
                    definition_id=definition.definition_id, below_version=definition.version,
                    after_work_key=self._after, limit=_PAGE,
                )
            except ProjectionLifecycleCorruptionError:
                self._read_failures += 1
                if self._read_failures < _MAX_READ_FAILURES:
                    logger.warning(
                        "Projection %s: retained work could not be read (attempt %s); retrying",
                        definition.definition_id, self._read_failures, exc_info=True,
                    )
                    continue
                logger.exception(
                    "Projection %s: retained work could not be read; the rest stays pending for review",
                    definition.definition_id,
                )
                return self._finish(failed=self._report.failed + 1, note="retained_read_failed")
            self._read_failures = 0
            for token in page:
                if should_stop():
                    return self._pause(STOPPED)
                outcome = _resolve_token(self._queue, self._registration, token)
                self._after = token.work_key
                if outcome == _SUPERSEDED:
                    # A newer version is now shared-current: this host's version can no longer
                    # migrate or retire anything, so stop asking the policy about the rest.
                    return self._finish(
                        concurrent=self._report.concurrent + 1, note="superseded_during_startup",
                    )
                name = _REPORT_FIELD[outcome]
                self._report = replace(self._report, **{name: getattr(self._report, name) + 1})
                # Checked after each item, so every slice makes progress however small its budget.
                if deadline is not None and time.monotonic() >= deadline:
                    return self._pause(RUNNING)
            if len(page) < _PAGE:
                return self._finish()
            logger.info(
                "Projection %s v%s retained work in progress: %s",
                definition.definition_id, definition.version, _counts(self._report),
            )
            self._progress()

    def _pause(self, state: str) -> ProjectionUpgradeReport:
        self._report = replace(self._report, state=state)
        self._progress()
        return self._report

    def _finish(self, **changes: object) -> ProjectionUpgradeReport:
        self._report = replace(self._report, state=DONE, **changes)
        report = self._report
        if report.migrated or report.retired or report.held or report.failed or report.concurrent:
            logger.info(
                "Projection %s v%s retained work: %s%s",
                report.definition_id, report.installed_version, _counts(report),
                f" note={report.note}" if report.note else "",
            )
        self._progress()
        return report

    def _progress(self) -> None:
        if self._on_progress is None:
            return
        try:
            self._on_progress(self._report)
        except Exception:
            logger.warning(
                "Projection %s: could not record retained-work progress", self.definition_id, exc_info=True,
            )


_REPORT_FIELD = {
    "migrate": "migrated", "retire": "retired", "held": "held", "concurrent": "concurrent", "failed": "failed",
}


def _counts(report: ProjectionUpgradeReport) -> str:
    return (
        f"migrated={report.migrated} retired={report.retired} held_for_review={report.held} "
        f"resolved_elsewhere={report.concurrent} failed={report.failed}"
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
    # TypeError out of the pass instead of leaving that one item for review.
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
            "Projection %s: a newer definition was published meanwhile; leaving %s and the "
            "rest of this host's retained work for that host",
            token.definition_id, token.work_key,
        )
        return _SUPERSEDED
    return action
