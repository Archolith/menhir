"""Application helpers for deterministic project-structure ingestion."""

from __future__ import annotations

import asyncio
import hashlib
import os
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Protocol

from menhir.domain.erased_write import ERASE_IN_PROGRESS_CODE, ErasedWriteRefusedError
from menhir.infrastructure.http_reply import reply_lost
from menhir.services.reingest_after_erase import (
    queue_under_reingest_key,
    reingest_refusal_detail,
)

if TYPE_CHECKING:
    from menhir.infrastructure.project_scanner import ProjectScanResult


def _default_project_name(path: str) -> str:
    """Derive a project name in synchronous code so path probing stays off the event loop."""
    return os.path.basename(os.path.normpath(path))


class ProjectIngestBackend(Protocol):
    """Backend capabilities required by the project-ingest application workflow."""

    async def scan_and_write_project(
        self,
        path: str,
        *,
        name: str | None,
        force: bool,
        session_id: str,
        user_id: str,
        force_identity: bool = False,
        function_folders: list[str] | None = None,
        narrative_namespace: str | None = None,
    ) -> dict[str, Any]: ...

    async def queue_episode(
        self,
        text: str,
        *,
        user_id: str,
        session_id: str,
        source: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]: ...


def _scan_idempotency_key(narrative: str) -> str:
    return "project-scan:" + hashlib.sha256(narrative.encode("utf-8")).hexdigest()


def narrative_marker(narrative: str, namespace: str | None) -> str:
    """Name one summary in one namespace, without keeping its text."""
    named = f"{(namespace or '').strip()}\0{narrative}"
    return hashlib.sha256(named.encode("utf-8")).hexdigest()


class ProjectEpisodeStatus(str, Enum):
    """Outcome of the best-effort semantic episode queue step."""

    NOT_REQUESTED = "not_requested"
    QUEUED = "queued"
    FAILED = "failed"
    ERROR = "error"
    OUTCOME_UNKNOWN = "outcome_unknown"
    REFUSED = "refused"
    NO_NARRATIVE = "no_narrative"


@dataclass(frozen=True)
class ProjectEpisodeOutcome:
    status: ProjectEpisodeStatus
    episode_id: str | None = None
    error: str | None = None
    #: The refusal code when ``status`` is REFUSED.
    code: str | None = None


@dataclass(frozen=True)
class ProjectIngestOutcome:
    """Transport-neutral result of project structure scan and episode queueing."""

    project_name: str
    counts: dict[str, Any] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    background: bool = False
    skipped: bool = False
    error: str | None = None
    #: CF-257. Set when the scan could not settle WHICH identity to write under. This is not a
    #: success and not an error: no work was done and the caller can retry with a decision. It
    #: needs its own field because a zero-count result is indistinguishable from a real scan of an
    #: empty project -- which is exactly how "Scanned demo: 0 entities, 0 edges" got reported as
    #: success while nothing had been written.
    needs_decision: dict[str, Any] | None = None
    #: The project's Menhir id (UUID) the scan settled under. Identity lives only in Menhir's
    #: graph, so this is how a caller (or Beacon's ``--memory-project``) learns it.
    project_id: str | None = None
    episode: ProjectEpisodeOutcome = field(
        default_factory=lambda: ProjectEpisodeOutcome(ProjectEpisodeStatus.NOT_REQUESTED)
    )


def build_project_narrative(scan: ProjectScanResult) -> str:
    """Build the bounded Graphiti narrative associated with a structure scan."""

    parts: list[str] = []
    parts.append(f'Project "{scan.name}" is a {scan.stack} project at {scan.root_path}.')

    if scan.description:
        parts.append(f"\nDescription: {scan.description}")

    entrypoints = [file for file in scan.files if file.role == "entrypoint"]
    if entrypoints:
        parts.append("\nEntrypoints:")
        for file in entrypoints[:10]:
            parts.append(f"- {file.rel_path} — {file.description or 'entry point'}")

    if scan.directories:
        parts.append("\nKey directories:")
        for directory in scan.directories[:20]:
            description = f" — {directory.purpose}" if directory.purpose else ""
            parts.append(f"- {directory.rel_path}/{description}")

    source_files = [file for file in scan.files if file.role == "file"]
    if source_files:
        parts.append("\nKey files:")
        for file in source_files[:30]:
            parts.append(f"- {file.rel_path}")

    if scan.endpoints:
        parts.append("\nExposed endpoints:")
        for endpoint in scan.endpoints[:20]:
            parts.append(
                f"- {endpoint.name} ({endpoint.kind}) in {endpoint.file_path}"
            )

    if scan.test_edges:
        parts.append("\nTest coverage:")
        for test_edge in scan.test_edges[:15]:
            parts.append(f"- {test_edge.test_path} tests {test_edge.source_path}")

    if scan.dependencies:
        dependency_list = ", ".join(scan.dependencies[:30])
        parts.append(f"\nDependencies: {dependency_list}")

    if scan.cross_project_refs:
        parts.append("\nCross-project references:")
        for reference in scan.cross_project_refs:
            parts.append(
                f"- {scan.name} → {reference.target_project} via "
                f"{reference.mechanism} ({reference.evidence})"
            )

    narrative = "\n".join(parts)
    if len(narrative) > 4000:
        narrative = narrative[:3950] + "\n... [truncated]"
    return narrative


async def execute_project_ingest(
    backend: ProjectIngestBackend,
    *,
    path: str,
    name: str | None,
    force: bool,
    session_id: str,
    user_id: str,
    queue_timeout_s: float = 10.0,
    namespace: str | None = None,
    force_identity: bool = False,
    identity_action: str | None = None,
    adopt_project_id: str | None = None,
    function_folders: list[str] | None = None,
) -> ProjectIngestOutcome:
    """Run project scan/write and best-effort semantic queueing outside transport code.

    ``namespace`` scopes only the QUEUED EPISODE. The structure graph this also writes is
    deliberately shared -- it indexes a codebase by project, and `query_structure` documents
    that namespace scopes only its Todo section. The episode is different in kind: it becomes
    recallable tenant memory through the same `queue_episode` call `add_memory` makes, so
    omitting the argument sent a pinned caller's project narrative to the default group.
    """

    project_name = name or await asyncio.to_thread(_default_project_name, path)
    if not await asyncio.to_thread(os.path.isdir, path):
        return ProjectIngestOutcome(
            project_name=project_name,
            error=f"not a directory: {path}",
        )

    result = await backend.scan_and_write_project(
        path,
        name=name,
        force=force,
        session_id=session_id,
        user_id=user_id,
        # Forwarded only when set, matching `namespace` below: the override is rare and this
        # keeps the call byte-identical for every caller that does not use it, so no existing
        # contract test has to be rewritten to accommodate a parameter it never passes.
        **({"force_identity": True} if force_identity else {}),
        **({"identity_action": identity_action} if identity_action else {}),
        **({"adopt_project_id": adopt_project_id} if adopt_project_id else {}),
        **({} if function_folders is None else {"function_folders": function_folders}),
        **({"narrative_namespace": namespace} if namespace else {}),
    )
    if result.get("status") == "needs_decision":
        return ProjectIngestOutcome(project_name=project_name, needs_decision=result)
    # A skipped scan queues its narrative too: the run that wrote the structure may have lost its
    # reply before it got that far (#1810). Already queued is the normal case and stays silent.
    skipped = bool(result.get("skipped"))
    nothing_queued = ProjectEpisodeOutcome(ProjectEpisodeStatus.NOT_REQUESTED)
    narrative = str(result.get("narrative") or "")
    episode = (
        nothing_queued if skipped else ProjectEpisodeOutcome(ProjectEpisodeStatus.NO_NARRATIVE)
    )
    if narrative:
        try:
            # Forwarded only when set, so an unpinned caller produces a byte-identical
            # `queue_episode` call to the one made before this parameter existed.
            scope = {"namespace": namespace} if namespace else {}

            def queue(key: str):
                return backend.queue_episode(
                    narrative,
                    user_id=user_id,
                    session_id=session_id,
                    source="project-scan",
                    idempotency_key=key,
                    **scope,
                )

            # Scan-derived: a re-run of the same scan after a timeout whose durable
            # write did land replays the existing episode instead of adding a second.
            key = _scan_idempotency_key(narrative)
            queued = await asyncio.wait_for(
                # Only a scan that ran again may store erased text again, under a derived key.
                queue(key) if skipped else queue_under_reingest_key(queue, key),
                timeout=queue_timeout_s,
            )
            episode_id = queued.get("episode_id")
            if (
                episode_id
                and queued.get("idempotent_replay")
                and str(queued.get("processing_state") or "").upper() == "FAILED"
            ):
                # The same narrative replays the earlier episode, which failed: QUEUED would
                # hide that nothing will extract it until it is retried.
                episode = ProjectEpisodeOutcome(
                    ProjectEpisodeStatus.FAILED,
                    episode_id=str(episode_id),
                    error=(
                        f"the earlier scan's episode {episode_id} failed; re-scanning replays it. "
                        f"Retry it with force_reenrich(episode_uuid={episode_id})"
                    ),
                )
            elif skipped and queued.get("idempotent_replay"):
                episode = nothing_queued
            else:
                episode = ProjectEpisodeOutcome(
                    ProjectEpisodeStatus.QUEUED if episode_id else ProjectEpisodeStatus.FAILED,
                    episode_id=str(episode_id) if episode_id else None,
                )
        except asyncio.TimeoutError:
            # The durable write runs in a thread that cancellation does not stop, so the
            # episode may already be saved: not "deferred".
            episode = ProjectEpisodeOutcome(ProjectEpisodeStatus.OUTCOME_UNKNOWN)
        except ErasedWriteRefusedError as exc:
            # force=True: the scan is written, and a skipped re-run never stores erased text.
            erased = skipped and exc.code != ERASE_IN_PROGRESS_CODE
            episode = nothing_queued if erased else ProjectEpisodeOutcome(
                ProjectEpisodeStatus.REFUSED,
                error=reingest_refusal_detail(exc, rerun=" with force=True"),
                code=exc.code,
            )
        except Exception as exc:
            episode = (
                ProjectEpisodeOutcome(ProjectEpisodeStatus.OUTCOME_UNKNOWN, error="no reply arrived")
                if reply_lost(exc)
                else ProjectEpisodeOutcome(ProjectEpisodeStatus.ERROR, error=str(exc))
            )

    return ProjectIngestOutcome(
        project_name=project_name,
        counts=dict(result.get("counts") or {}),
        meta=dict(result.get("meta") or {}),
        background=bool(result.get("background", False)),
        skipped=skipped,
        project_id=result.get("project_id"),
        episode=episode,
    )


__all__ = [
    "ProjectEpisodeOutcome",
    "ProjectEpisodeStatus",
    "ProjectIngestBackend",
    "ProjectIngestOutcome",
    "build_project_narrative",
    "execute_project_ingest",
    "narrative_marker",
]
