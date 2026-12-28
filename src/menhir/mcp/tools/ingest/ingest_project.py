"""MCP tool: ingest_project — scan a project directory into the memory graph."""

from __future__ import annotations

from menhir.mcp.service_access import get_mcp_session
from menhir.mcp.tools.base import BaseTextTool
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.contracts import ToolScope
from menhir.services.project_ingest import (
    ProjectEpisodeStatus,
    ProjectIngestOutcome,
    execute_project_ingest,
)


async def ingest_project(
    path: str,
    name: str | None = None,
    force: bool = False,
    namespace: str = "",
    force_identity: bool = False,
    identity_action: str | None = None,
    adopt_project_id: str | None = None,
    function_folders: list[str] | None = None,
) -> str:
    """Scan a project directory and ingest its structure into the memory graph.

    Creates entities for the project, directories, files, endpoints, and
    dependencies, plus edges for CONTAINS, DEPENDS_ON, TESTS, IMPORTS,
    EXPOSES, and CALLS relationships. Also queues a narrative episode for
    Graphiti-based semantic extraction.

    Args:
        path: Absolute path to the project root directory.
        name: Project name override (default: directory basename).
        force: Re-scan even if the project fingerprint has not changed.
        namespace: Optional silo for the QUEUED EPISODE -- the recallable memory this
            produces. Empty = default/global behavior. The structural graph itself is shared
            and is keyed by project, not by namespace.
        force_identity: Operator-tier override for the CF-257 identity guard -- scan a submodule
            or a directory whose basename is already claimed by another project.
            Deliberately writes across an identity boundary; the second scan prunes the first
            project's files.
        function_folders: Folders whose functions and calls to keep, such as ["kernel", "mm"], with no
            limit on their number. The server fills in the other folders of a large project later, in the
            background; until then their files keep imports and test links only. Remembered for later
            scans: leave it out to keep the stored choice. ["."] means every folder at once, and [] goes
            back to the default, the functions of the whole project up to a limit.

    Returns:
        Summary of entities and edges written plus episode queue status.
    """
    return await IngestProjectTool().execute(
        path=path, name=name, force=force, namespace=namespace,
        **({"force_identity": True} if force_identity else {}),
        **({"identity_action": identity_action} if identity_action else {}),
        **({"adopt_project_id": adopt_project_id} if adopt_project_id else {}),
        **({} if function_folders is None else {"function_folders": function_folders}),
    )


class IngestProjectTool(BaseTextTool):
    writes_namespace = True
    write_refusal_prefix = "Cannot ingest project"
    name = "ingest_project"
    # NAMESPACED: see `execute_project_ingest` -- the structure write is shared by design, the
    # queued episode is tenant memory and was landing in the default group regardless of the
    # caller's pin (CF-220's escape in a fourth tool).
    scope = ToolScope.NAMESPACED
    title = "Ingest Project"
    oauth_scopes = ("menhir:write",)
    read_only_hint = False
    destructive_hint = False
    open_world_hint = True
    description = "Scan a project directory and ingest its structure into the memory graph."

    def timeout_for(
        self, path: str = "", name: str | None = None,
        force: bool = False, **_unused: object,
    ) -> int:
        # timeout_for is dispatched with the caller's raw kwargs, so it must
        # accept everything endpoint accepts (including namespace).
        return 120

    async def endpoint(
        self,
        path: str,
        name: str | None = None,
        force: bool = False,
        namespace: str = "",
        force_identity: bool = False,
        identity_action: str | None = None,
        adopt_project_id: str | None = None,
        function_folders: list[str] | None = None,
    ) -> str:
        """Scan a project directory and ingest its structure into the memory graph.

        Args:
            path: Absolute path to the project root directory.
            name: Project name override (default: directory basename).
            force: Re-scan even if the project fingerprint has not changed.
            function_folders: Folders whose functions and calls to keep, such as ["kernel", "mm"], with no
                limit on their number. The server fills in the other folders of a large project later, in the
                background; until then their files keep imports and test links only. Remembered for later
                scans: leave it out to keep the stored choice. ["."] means every folder at once, and [] goes
                back to the default, the functions of the whole project up to a limit.

        Returns:
            Summary of entities and edges written plus episode queue status.
        """
        backend = self.get_backend()
        session = get_mcp_session()
        from menhir.infrastructure.structure_write_fence import (
            StructureNameConflict,
            StructureNameOwned,
        )

        try:
            outcome = await execute_project_ingest(
                backend,
                path=path,
                name=name,
                force=force,
                session_id=session.session_id,
                user_id=session.user_id,
                # Forwarded only when set: byte-identical call when none is used.
                **({"force_identity": True} if force_identity else {}),
                **({"identity_action": identity_action} if identity_action else {}),
                **({"adopt_project_id": adopt_project_id} if adopt_project_id else {}),
                **({"namespace": namespace} if namespace else {}),
                **({} if function_folders is None else {"function_folders": function_folders}),
            )
        except (StructureNameConflict, StructureNameOwned) as exc:
            # This checkout is already indexed under another name, or the name is owned by
            # another bound project: a refusal with a stable code, not an internal error and
            # not a "Scanned ..." success that writes nothing.
            raise McpToolRefusal(str(exc), code="name_conflict") from exc
        return _format_project_ingest_outcome(outcome)


def _format_project_ingest_outcome(outcome: ProjectIngestOutcome) -> str:
    """Format a transport-neutral project-ingest outcome for the MCP text surface."""

    if outcome.needs_decision:
        nd = outcome.needs_decision
        lines = [
            f"NOT SCANNED -- {outcome.project_name} needs an identity decision "
            f"({nd.get('reason')}).",
            f"  directory: {nd.get('directory')}",
        ]
        for c in nd.get("candidates") or []:
            lines.append(
                f"  candidate: project_id={c.get('project_id')} "
                f"name={c.get('display_name')} entities={c.get('entity_count')} "
                f"last_scan={c.get('last_scan')} recorded_root={c.get('recorded_root_path')}"
            )
        if not (nd.get("candidates") or []):
            lines.append("  no candidate: nothing recorded at this directory.")
        lines.append(
            "  Retry with identity_action='adopt' and adopt_project_id=<id> to continue an "
            "existing project, or identity_action='new' to mint a fresh identity."
        )
        raise McpToolRefusal(chr(10).join(lines), code="needs_decision")
    if outcome.error:
        raise McpToolRefusal(outcome.error)
    identity = f" (project_id={outcome.project_id})" if outcome.project_id else ""
    if outcome.episode.status is ProjectEpisodeStatus.REFUSED and not outcome.skipped:
        # A refusal is never a success: the structural scan itself was still written.
        written = (
            "the structure write is running in background"
            if outcome.background
            else "the project structure was written"
        )
        raise McpToolRefusal(
            f"Scanned {outcome.project_name}{identity}: {written}, but {outcome.episode.error}.",
            code=outcome.episode.code,
        )

    episode_status = {
        ProjectEpisodeStatus.QUEUED: f"episode_id={outcome.episode.episode_id}",
        ProjectEpisodeStatus.FAILED: (
            f"episode queue failed (episode_id={outcome.episode.episode_id}): "
            f"{outcome.episode.error}"
            if outcome.episode.error
            else "episode queue failed"
        ),
        ProjectEpisodeStatus.OUTCOME_UNKNOWN: (
            f"episode queue outcome unknown ({outcome.episode.error or 'timed out'}; "
            "the episode may already be saved). "
            "Re-running the scan saves it if it is missing"
        ),
        ProjectEpisodeStatus.ERROR: f"episode queue error: {outcome.episode.error}",
        ProjectEpisodeStatus.NO_NARRATIVE: "no narrative (skipped or empty)",
        ProjectEpisodeStatus.NOT_REQUESTED: "episode queue pending",
        # Only a skipped scan gets here with it, and only while an erase runs.
        ProjectEpisodeStatus.REFUSED: (
            "an erase is in progress, so it is not known whether the summary is saved. "
            "Run the scan again later"
        ),
    }[outcome.episode.status]

    if outcome.skipped:
        text = (
            f"Skipped {outcome.project_name}{identity}: fingerprint unchanged. "
            f"Use force=True to re-scan."
        )
        if outcome.episode.status is ProjectEpisodeStatus.NOT_REQUESTED:
            return text
        return f"{text} Semantic episode: {episode_status}"

    counts = outcome.counts
    meta = outcome.meta
    dirs = meta.get("dirs", "?")
    files = meta.get("files", "?")
    deps = meta.get("deps", "?")
    endpoints = meta.get("endpoints", "?")
    imports = meta.get("imports", "?")
    test_edges = meta.get("test_edges", "?")
    cross_refs = meta.get("cross_refs", "?")
    symbols = meta.get("symbols", "?")
    call_edges = meta.get("call_edges", "?")
    status_line = (
        "Graph write running in background — check server log for completion."
        if outcome.background
        else f"{counts.get('entities', 0)} entities, {counts.get('edges', 0)} edges written."
    )

    return (
        f"Scanned {outcome.project_name}{identity}: {status_line} "
        f"Semantic episode: {episode_status}\n"
        f"  dirs={dirs}, files={files}, "
        f"deps={deps}, endpoints={endpoints}, "
        f"imports={imports}, test_edges={test_edges}, "
        f"cross_refs={cross_refs}, symbols={symbols}, call_edges={call_edges}"
    )


# --- hosted-repository registry tools (P3a): operator host/unhost, readonly list ---
# Hosting is an explicit operator act (a client claim never creates a repository),
# so host/unhost are operator tier; listing follows the list_todos convention.


async def host_repository(remote_url: str) -> str:
    """Mark a remote repository as hosted in Menhir's graph.

    Idempotent: hosting the same remote again (in any spelling) returns the
    same repository id and never creates a second repository.

    Args:
        remote_url: The repository's remote URL, e.g.
            ``https://github.com/org/repo.git`` or ``git@github.com:org/repo.git``.

    Returns:
        The repository id and remote key now marked hosted.
    """
    return await HostRepositoryTool().execute(remote_url=remote_url)


async def unhost_repository(remote_url: str) -> str:
    """Mark a hosted repository as no longer hosted. Existing projects are untouched.

    Args:
        remote_url: The repository's remote URL (any spelling of it).

    Returns:
        The repository id and remote key now marked unhosted.
    """
    return await UnhostRepositoryTool().execute(remote_url=remote_url)


async def list_hosted_repositories(include_unhosted: bool = False) -> str:
    """List repositories an operator has marked hosted.

    Args:
        include_unhosted: Also list repositories that were hosted and later
            unhosted (default false).

    Returns:
        One line per repository: remote key, repository id, hosted_by/at.
    """
    return await ListHostedRepositoriesTool().execute(include_unhosted=include_unhosted)


class _HostedRepositoryTool(BaseTextTool):
    """Shared posture: GLOBAL scope (repositories are not namespace data).

    The registry is reached through the backend (runtime or backend-client), never directly.
    """

    scope = ToolScope.GLOBAL
    open_world_hint = False

    def _hosted_by(self) -> str:
        try:
            user_id = get_mcp_session().user_id
        except Exception:
            return "operator"
        return str(user_id or "").strip() or "operator"


class HostRepositoryTool(_HostedRepositoryTool):
    name = "host_repository"
    required_tier = "operator"
    title = "Host Repository"
    oauth_scopes = ("menhir:admin",)
    read_only_hint = False
    destructive_hint = False
    description = (
        "Mark a remote repository as hosted (operator tier). Idempotent: the same "
        "remote in any spelling returns the same repository id."
    )

    async def endpoint(self, remote_url: str) -> str:
        """Mark the repository named by *remote_url* as hosted.

        Args:
            remote_url: The repository's remote URL.
        """
        try:
            result = await self.get_backend().host_repository(
                remote_url, hosted_by=self._hosted_by()
            )
        except ValueError as exc:
            raise McpToolRefusal(str(exc), code="invalid_argument") from exc
        return (
            f"Hosted repository {result.get('key')} "
            f"repository_id={result.get('repository_id')} "
            f"hosted_by={result.get('hosted_by')} hosted_at={result.get('hosted_at')}"
        )


class UnhostRepositoryTool(_HostedRepositoryTool):
    name = "unhost_repository"
    required_tier = "operator"
    title = "Unhost Repository"
    oauth_scopes = ("menhir:admin",)
    read_only_hint = False
    destructive_hint = False
    description = (
        "Mark a hosted repository as no longer hosted (operator tier). Existing "
        "projects are untouched; re-hosting later restores the same repository."
    )

    async def endpoint(self, remote_url: str) -> str:
        """Mark the repository named by *remote_url* as not hosted.

        Args:
            remote_url: The repository's remote URL.
        """
        try:
            result = await self.get_backend().unhost_repository(remote_url)
        except ValueError as exc:
            code = "not_found" if "not found" in str(exc) else "invalid_argument"
            raise McpToolRefusal(str(exc), code=code) from exc
        return (
            f"Unhosted repository {result.get('key')} "
            f"repository_id={result.get('repository_id')} "
            f"unhosted_at={result.get('unhosted_at')}"
        )


class ListHostedRepositoriesTool(_HostedRepositoryTool):
    name = "list_hosted_repositories"
    # readonly tier: a read/list tool, following list_todos / list_artifacts /
    # list_candidates (readonly tier, menhir:read scope, read-only hint).
    required_tier = "readonly"
    title = "List Hosted Repositories"
    oauth_scopes = ("menhir:read",)
    read_only_hint = True
    destructive_hint = False
    description = (
        "List repositories an operator has marked hosted, with their remote keys "
        "and repository ids. Read-only."
    )

    async def endpoint(self, include_unhosted: bool = False) -> str:
        """List hosted repositories, oldest key first.

        Args:
            include_unhosted: Also list repositories that were later unhosted.
        """
        rows = await self.get_backend().list_hosted_repositories(
            include_unhosted=bool(include_unhosted)
        )
        if not rows:
            return "No hosted repositories."
        lines = [f"hosted repositories ({len(rows)}):"]
        for row in rows:
            state = "hosted" if row.get("hosted") else "unhosted"
            lines.append(
                f"- {row.get('key')} repository_id={row.get('repository_id')} "
                f"{state} hosted_by={row.get('hosted_by')} hosted_at={row.get('hosted_at')}"
            )
        return "\n".join(lines)
