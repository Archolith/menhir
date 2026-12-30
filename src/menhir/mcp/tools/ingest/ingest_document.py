"""MCP tool: ingest_document — feed a doc/markdown/text file into the memory graph."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os

from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.infrastructure.http_reply import reply_lost
from menhir.mcp.service_access import get_mcp_session
from menhir.mcp.tools.base import BaseTextTool
from menhir.mcp.telemetry.tracker import McpToolRefusal
from menhir.mcp.contracts import ToolScope
from menhir.services.reingest_after_erase import (
    queue_under_reingest_key,
    reingest_refusal_detail,
)

logger = logging.getLogger(__name__)


async def ingest_document(
    path: str,
    project: str | None = None,
    document_type: str = "generic",
    namespace: str = "",
    identity_action: str | None = None,
    adopt_project_id: str | None = None,
) -> str:
    """Ingest a document or markdown file into the memory graph.

    Creates a structural document entity in Neo4j (queryable via blast_radius
    and file_context) and queues a narrative episode for Graphiti semantic
    extraction, giving the memory graph full knowledge of the document's content.

    Supports any text file: .md, .txt, .rst, .adoc, plain prose, specs, READMEs.

    Args:
        path: Absolute path to the file to ingest.
        project: Project/namespace label for the document (default: parent
            directory name). Use the same value as the associated ingest_project
            call to co-locate the document with its project's structural graph.
        document_type: Type of document (generic, wiki_article, reference_article).
            Used for filtering documents in recall/queries.
        namespace: Optional silo for the QUEUED EPISODE -- the recallable memory this
            produces. Empty = default/global behavior. Note this is unrelated to `project`,
            which labels the shared structure graph and is not a tenancy boundary.
        identity_action: Optional typed identity decision action for a retry.
        adopt_project_id: Existing durable identity selected by an adopt action.

    Returns:
        Summary of the entity written and episode queue status.
    """
    return await IngestDocumentTool().execute(
        path=path, project=project, document_type=document_type, namespace=namespace,
        identity_action=identity_action, adopt_project_id=adopt_project_id,
    )


class IngestDocumentTool(BaseTextTool):
    writes_namespace = True
    write_refusal_prefix = "Cannot ingest document"
    name = "ingest_document"
    # NAMESPACED, not OBJECT: the structure node this writes is deliberately shared (the
    # structure graph is an index of a codebase keyed by project, and `query_structure`
    # documents that namespace scopes only its Todo section). The EPISODE it queues is not --
    # that becomes recallable tenant memory through the same `queue_episode` call `add_memory`
    # makes. Omitting the argument sent it to the default group regardless of the caller's pin,
    # which is CF-220's escape in a third tool.
    scope = ToolScope.NAMESPACED
    title = "Ingest Document"
    oauth_scopes = ("menhir:write",)
    read_only_hint = False
    destructive_hint = False
    open_world_hint = True
    description = "Ingest a doc/markdown/text file into the memory graph as a document entity + semantic episode."

    def timeout_for(
        self, path: str = "", project: str | None = None,
        document_type: str = "generic", identity_action: str | None = None,
        adopt_project_id: str | None = None, **_unused: object,
    ) -> int:
        # timeout_for is dispatched with the caller's raw kwargs, so it must
        # accept everything endpoint accepts (including namespace).
        return 30

    async def endpoint(
        self, path: str, project: str | None = None, document_type: str = "generic",
        namespace: str = "", identity_action: str | None = None,
        adopt_project_id: str | None = None,
    ) -> str:
        if not await asyncio.to_thread(os.path.isfile, path):
            raise McpToolRefusal(f"not a file: {path}")

        backend = self.get_backend()
        session = get_mcp_session()
        from menhir.infrastructure.structure_write_fence import (
            StructureNameConflict,
            StructureNameOwned,
        )

        try:
            result = await backend.ingest_document(
                path,
                project=project,
                session_id=session.session_id,
                user_id=session.user_id,
                document_type=document_type,
                identity_action=identity_action,
                adopt_project_id=adopt_project_id,
            )
        except (StructureNameConflict, StructureNameOwned) as exc:
            # The structure name is already claimed (this checkout under another name, or
            # another bound project): a refusal with a stable code, before any episode is queued.
            raise McpToolRefusal(str(exc), code="name_conflict") from exc

        if result.get("status") == "needs_decision":
            raise McpToolRefusal(json.dumps(result, sort_keys=True), code="needs_decision")

        structure_project = result.get("structure_project", "")
        structure_path = result.get("structure_path", "")
        content_length = result.get("content_length", 0)
        doc_type = result.get("document_type", "generic")
        narrative = result.get("narrative", "")

        # Queue narrative episode for Graphiti enrichment (best-effort, non-blocking)
        episode_status = "episode queue pending"
        if narrative:
            try:
                def queue(key: str):
                    return backend.queue_episode(
                        narrative,
                        user_id=session.user_id,
                        session_id=session.session_id,
                        source="document-ingest",
                        idempotency_key=key,
                        # Forwarded only when set: byte-identical call when unpinned.
                        **({"namespace": namespace} if namespace else {}),
                    )

                ep_result = await asyncio.wait_for(
                    # Document-derived and free of occurred_at, so a re-run of the same
                    # document replays the existing episode instead of adding a second.
                    queue_under_reingest_key(
                        queue,
                        "document-ingest:" + hashlib.sha256(narrative.encode("utf-8")).hexdigest(),
                    ),
                    timeout=10,
                )
                episode_id = ep_result.get("episode_id")
                if (
                    episode_id
                    and ep_result.get("idempotent_replay")
                    and str(ep_result.get("processing_state") or "").upper() == "FAILED"
                ):
                    episode_status = (
                        f"episode queue failed (episode_id={episode_id}): the earlier "
                        f"ingest's episode failed; re-ingesting replays it. "
                        f"Retry it with force_reenrich(episode_uuid={episode_id})"
                    )
                else:
                    episode_status = (
                        f"episode_id={episode_id}" if episode_id else "episode queue failed"
                    )
            except asyncio.TimeoutError:
                # The durable write runs in a thread that cancellation does not stop.
                episode_status = (
                    "episode queue outcome unknown (timed out; the episode may already be "
                    "saved). Re-running the ingest is safe: it will not create a duplicate"
                )
            except ErasedWriteRefusedError as exc:
                # A refusal is never a success: the structural entity above was still written.
                raise McpToolRefusal(
                    f"Ingested {os.path.basename(path)}: the document entity was written, but "
                    f"{reingest_refusal_detail(exc, rerun=' by running the ingest again')}.",
                    code=exc.code,
                ) from exc
            except Exception as exc:
                logger.warning("ingest_document episode queue failed: %s", type(exc).__name__)
                episode_status = (
                    "episode queue outcome unknown (no reply arrived; the episode may already be "
                    "saved). Re-running the ingest is safe: it will not create a duplicate"
                    if reply_lost(exc)
                    else f"episode queue error ({type(exc).__name__}); see the server log"
                )
        else:
            episode_status = "no content (empty file)"

        filename = os.path.basename(path)
        return (
            f"Ingested {filename}: entity written. Semantic episode: {episode_status}\n"
            f"  project={structure_project}, path={structure_path}, "
            f"document_type={doc_type}, content_length={content_length} chars"
        )
