"""CandidateService - approve/reject workflow for the CANDIDATE review tier.

Candidates (scope='CANDIDATE') are low-trust, human-reviewable signals written
directly by emitters such as cth.painscan. They are not recalled until approved.

This service is the canonical, contradiction-checked approval path used by the
running backend (MCP / agent-driven approval):

  approve(uuid): fetch -> embed the name -> promote CANDIDATE -> PERSISTENT (with the
                 embedding, and the content as summary when it has none) -> run the SAME
                 contradiction check consolidation uses on freshly-promoted nodes
                 (LifecycleService._check_contradictions_batch). The embed and the check
                 are best-effort: neither failing blocks an approval. The check can merge
                 the new memory into a near-duplicate, as it does for any promoted node.
  reject(uuid):  delete the CANDIDATE node.

Both take an opt-in ``namespace`` enforced in the repository write. The MCP tools
(list_candidates, review_candidate) call this service.

Note: deliberately does NOT use the lifecycle "user_flagged" auto-promote shortcut,
which skips the contradiction check.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from menhir.domain.erased_write import ErasedWriteRefusedError
from menhir.domain.secret_scrub import ensure_scrubbed
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.openai_rate_limit import await_with_backoff_aware_timeout
from menhir.infrastructure.send_guard import (
    ERASE_IN_PROGRESS,
    SendRefused,
    bind_send_guard,
    ids_readable_guard,
)
from menhir.services.candidate_approval import (
    approve_structured_candidate,
    reject_structured_candidate,
)
from menhir.services.lifecycle_service import LifecycleService
from menhir.services.name_embedding import EMBED_TIMEOUT_S, embed_entity_name

logger = logging.getLogger(__name__)

#: A hung embedder must not hold an approval; past this the candidate is approved unembedded.
#: Kept well under the stdio bridge's 30 s HTTP timeout, with no 429-backoff extension, so the
#: embed alone cannot make a caller see a failure for an approval that committed.
_EMBED_TIMEOUT_S = EMBED_TIMEOUT_S
#: Overall deadline for one approval's assertion-vector fill, across every row.
_VECTOR_FILL_BUDGET_S = 10.0


def _namespace_scope(namespace: str | None) -> dict[str, Any]:
    ns = namespace.strip() if isinstance(namespace, str) else ""
    return {"namespace": ns} if ns else {}


@dataclass
class CandidateService:
    """Approve/reject transitions for CANDIDATE-scope memory nodes."""

    graph_adapter: MemoryGraphAdapter
    lifecycle_service: LifecycleService
    #: Enqueues the evidence episode of a mention-form approval; None = unsupported.
    ingest_service: Any = None
    #: Version stamped on filled assertion vectors; None disables the fill.
    assertion_embed_version: str | None = None
    #: Overridable for tests; built lazily on the first mention-form reject.
    erasure_coordinator: Any = None

    def _coordinator(self) -> object:
        if self.erasure_coordinator is None:
            from menhir.services.erasure_coordinator import ErasureCoordinator

            self.erasure_coordinator = ErasureCoordinator(graph_adapter=self.graph_adapter)
        return self.erasure_coordinator

    async def list_candidates(
        self, *, source: str | None = None, limit: int = 100, namespace: str | None = None
    ) -> list[dict[str, Any]]:
        scope = _namespace_scope(namespace)
        return await asyncio.to_thread(
            self.graph_adapter.list_candidates, source=source, limit=limit, **scope
        )

    def _embed_client(self) -> object | None:
        """The Graphiti client used for embedding, or None when unavailable."""
        return getattr(self.lifecycle_service, "graphiti_client", None)

    async def _require_readable(self, uuid: str, since: Mapping[str, int]) -> None:
        """``SendRefused`` when an erase has covered ``uuid`` since ``since`` was read."""
        if uuid not in await asyncio.to_thread(
            self.graph_adapter.readable_ids, [uuid], since=since
        ):
            raise SendRefused(ERASE_IN_PROGRESS)

    async def _name_embedding(
        self, name: str, *, uuid: str, since: Mapping[str, int]
    ) -> list[float] | None:
        """Embed the candidate's name the way Graphiti embeds an entity name, or None.

        Candidates are written by raw Cypher with no ``name_embedding``, the property vector
        recall reads (#431). Best-effort and bounded: no embedder, a failed call or a hung one
        still approves, and the result reports ``name_embedded: false``. ``uuid`` is the node's
        own uuid, without a revision; ``SendRefused`` once an erase covers it.
        """
        try:
            client = self._embed_client()
        except Exception:  # best-effort: never fail an approval reading the client
            logger.warning(
                "Name embedding failed for approved candidate=%s", uuid, exc_info=True
            )
            return None
        with bind_send_guard(
            ids_readable_guard(self.graph_adapter.readable_ids, [uuid], since=since)
        ):
            return await embed_entity_name(
                client,
                name,
                label=uuid,
                scrub=ensure_scrubbed,
                with_timeout=await_with_backoff_aware_timeout,
                timeout_s=_EMBED_TIMEOUT_S,
            )

    async def _assertion_vector(
        self, client: object, assertion_id: str, stated_span: str,
        *, since: Mapping[str, int], timeout_s: float,
    ) -> list[float] | None:
        """Embed one assertion's span, or None on a failed call; ``SendRefused`` once erased.

        An erase can start during an earlier send; this text must not go out after that.
        """
        await self._require_readable(assertion_id, since)
        with bind_send_guard(
            ids_readable_guard(self.graph_adapter.readable_ids, [assertion_id], since=since)
        ):
            return await embed_entity_name(
                client,
                stated_span,
                label=assertion_id,
                scrub=ensure_scrubbed,
                with_timeout=await_with_backoff_aware_timeout,
                timeout_s=timeout_s,
            )

    async def fill_missing_vectors(
        self,
        *,
        uuid: str | None = None,
        limit: int = 20,
        budget_s: float = _VECTOR_FILL_BUDGET_S,
    ) -> int:
        """Fill missing approval-founded assertion vectors within one overall deadline."""
        version = self.assertion_embed_version
        if not version:
            return 0
        try:
            client = self._embed_client()
            if getattr(client, "embed_query", None) is None:
                return 0
            deadline = time.monotonic() + max(0.0, budget_s)
            erasure_epochs = dict(
                await asyncio.to_thread(self.graph_adapter.namespace_erasure_epochs)
            )
            rows = await asyncio.to_thread(
                self.graph_adapter.unembedded_candidate_assertions, uuid=uuid, limit=limit
            )
            embedded: list[dict[str, Any]] = []
            for row in rows:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                assertion_id = str(row.get("assertion_id") or "")
                stated_span = str(row.get("stated_span") or "")
                try:
                    vector = await self._assertion_vector(
                        client, assertion_id, stated_span,
                        since=erasure_epochs, timeout_s=remaining,
                    )
                except SendRefused:
                    continue
                if vector is None:
                    break
                embedded.append({
                    "assertion_id": assertion_id,
                    "stated_span": stated_span,
                    "vector": vector,
                })
            if not embedded:
                return 0
            return int(await asyncio.to_thread(
                self.graph_adapter.store_candidate_assertion_vectors,
                rows=embedded,
                embed_version=version,
            ))
        except Exception as exc:
            logger.warning("Candidate vector fill failed (%s)", type(exc).__name__)
            return 0

    async def approve(
        self,
        uuid: str,
        *,
        namespace: str | None = None,
        evidence_tier: str = "agent",
        resume_only: bool = False,
    ) -> dict[str, Any]:
        """Approve a candidate: promote to PERSISTENT, then run the contradiction check.

        ``resume_only`` (the scheduler) never claims a structured candidate: a ``pending`` or
        ``failed`` one answers ``skipped`` untouched; plain candidates are never resumed.

        Returns a status dict. The contradiction check is best-effort - if semantic
        search is unavailable the promotion still stands and conflicts are caught by
        the next scheduled conflict scan. ``namespace`` (opt-in) confines the fetch and the
        promotion to that silo; a candidate in another silo reads as not_found. One that an erase
        covers is not promoted and answers ``erase_in_progress`` or ``erased``.
        """
        scope = _namespace_scope(namespace)
        erasure_epochs = dict(await asyncio.to_thread(self.graph_adapter.namespace_erasure_epochs))
        candidate = await asyncio.to_thread(self.graph_adapter.fetch_candidate, uuid, **scope)
        if candidate is not None and candidate.get("withheld"):
            # An erase covers it: its name must not reach the embedder, nor its facts the graph.
            return {"status": candidate["withheld"], "uuid": uuid}
        if candidate is None or candidate.get("structured"):
            # ``fetch_candidate`` filters scope='CANDIDATE', and an approved structured candidate
            # stays CANDIDATE with approval_state='done', so it is still returned here; the
            # approval read answers ``already_approved`` for it. ``evidence_tier`` is computed at
            # the trusted boundary and applies to the structured path only.
            state = await asyncio.to_thread(
                self.graph_adapter.read_candidate_approval, uuid=uuid, namespace=namespace
            )
            if state is not None and state.get("structured"):
                outcome = await approve_structured_candidate(
                    self.graph_adapter, uuid, state, namespace=namespace,
                    evidence_tier=evidence_tier, ingest_service=self.ingest_service,
                    resume_only=resume_only,
                )
                if (
                    outcome.get("status") in ("approved", "already_approved")
                    and not resume_only
                ):
                    await self.fill_missing_vectors(uuid=uuid)
                return outcome
            if candidate is None or candidate.get("structured"):
                # Missing, or gone between the two reads: never fall to the plain promote path.
                return {"status": "not_found", "uuid": uuid}

        node_uuid = str(candidate.get("uuid") or uuid)
        try:
            await self._require_readable(node_uuid, erasure_epochs)
            embedding = await self._name_embedding(
                str(candidate.get("name") or ""), uuid=node_uuid, since=erasure_epochs
            )
        except SendRefused:
            return {"status": "erase_in_progress", "uuid": uuid}
        promote_kwargs = dict(scope)
        if embedding is not None:
            promote_kwargs["name_embedding"] = embedding
        try:
            promoted = await asyncio.to_thread(
                self.graph_adapter.promote_candidate, uuid, **promote_kwargs
            )
        except ErasedWriteRefusedError as refused:  # the erase began after the fetch above
            return {"status": refused.code, "uuid": uuid}
        if not promoted:
            # Lost a race (already promoted/rejected) - treat as not found.
            return {"status": "not_found", "uuid": uuid}

        uuid = uuid.partition("@")[0]
        conflicts_detected = await self._check_approved(uuid, candidate, erasure_epochs)
        return {
            "status": "approved",
            "uuid": uuid,
            "scope": "PERSISTENT",
            "cluster_id": candidate.get("cluster_id"),
            "conflicts_detected": conflicts_detected,
            "name_embedded": embedding is not None,
        }

    async def _check_approved(
        self, uuid: str, candidate: dict[str, Any], erasure_epochs: dict[str, int]
    ) -> int:
        """Run the contradiction check on a just-approved candidate; returns the conflicts found."""
        try:
            # The contradiction check scopes semantic search by namespace. The key is set
            # only when the fetch projection carried one, so batch shape stays stable for
            # adapters whose candidates have no namespace.
            batch_entry: dict[str, Any] = {
                "uuid": uuid,
                "content": candidate.get("content") or "",
                "name": candidate.get("name") or "",
            }
            if candidate.get("namespace"):
                batch_entry["namespace"] = candidate.get("namespace")
            return await self.lifecycle_service._check_contradictions_batch(
                [batch_entry], since=erasure_epochs
            )
        except Exception:  # best-effort: never fail an approval on a check error
            logger.warning("Contradiction check failed for approved candidate=%s", uuid, exc_info=True)
            return 0

    async def reject(self, uuid: str, *, namespace: str | None = None) -> dict[str, Any]:
        """Reject a candidate: delete the CANDIDATE node. Returns a status dict.

        ``namespace`` (opt-in) confines the fetch and the delete to that silo.
        """
        scope = _namespace_scope(namespace)
        candidate = await asyncio.to_thread(self.graph_adapter.fetch_candidate, uuid, **scope)
        if candidate is None or candidate.get("structured"):
            # ``fetch_candidate`` filters scope='CANDIDATE', and an approved structured candidate
            # stays CANDIDATE with approval_state='done', so it is still returned here; the
            # approval read answers ``already_approved`` for it. The repository refusal is the
            # real guard; this only names the reason.
            state = await asyncio.to_thread(
                self.graph_adapter.read_candidate_approval, uuid=uuid, namespace=namespace
            )
            if state is not None and state.get("structured"):
                if state.get("approval_state") == "done":
                    return {"status": "already_approved", "uuid": uuid}
                if state.get("approval_state") in ("binding", "ingesting"):
                    return {
                        "status": "approval_in_progress", "uuid": uuid,
                        "phase": state["approval_state"],
                    }
                # Spec R4.4 / S5: a structured candidate that owns an evidence episode (either form)
                # or is mid-reject erases every episode first, under a reject claim token.
                outcome = await reject_structured_candidate(
                    self.graph_adapter, uuid, state, namespace=namespace,
                    erasure_coordinator=self._coordinator(),
                )
                if outcome is not None:
                    if outcome.get("status") == "rejected":
                        outcome["cluster_id"] = (candidate or {}).get("cluster_id")
                    return outcome
            if candidate is None:
                return {"status": "not_found", "uuid": uuid}

        rejected = await asyncio.to_thread(self.graph_adapter.reject_candidate, uuid, **scope)
        if not rejected:
            return {"status": "not_found", "uuid": uuid}

        return {
            "status": "rejected",
            "uuid": uuid,
            "cluster_id": candidate.get("cluster_id"),
        }
