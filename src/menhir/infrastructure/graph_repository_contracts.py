"""Typed contracts for the repository families returned by ``GraphBackend``.

Each protocol mirrors the public API of the corresponding Neo4j repository
(``CandidateRepository``, ``VerifierRepository``, ``TodoRepository`` and
``ViewProjectionRepairRepository``) exactly: parameter names, kinds, defaults
and annotations. The FalkorDBLite implementations satisfy the same protocols
structurally.

This module is a leaf: it imports no repository implementation at runtime.
``ViewProjectionRepairClaim`` is imported only under ``TYPE_CHECKING`` because
``view_projection_repair`` imports ``neo4j``, which imports ``graph_backend``,
which imports this module -- a runtime import here would close that cycle.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from menhir.infrastructure.view_projection_repair import ViewProjectionRepairClaim

__all__ = [
    "CandidateRepositoryContract",
    "VerifierRepositoryContract",
    "TodoRepositoryContract",
    "ViewProjectionRepairRepositoryContract",
    "CandidatesContract",
    "VerifiersContract",
    "TodosContract",
    "ViewProjectionRepairsContract",
    "CandidateRepositoryProtocol",
    "VerifierRepositoryProtocol",
    "TodoRepositoryProtocol",
    "ViewProjectionRepairRepositoryProtocol",
]


@runtime_checkable
class CandidateRepositoryContract(Protocol):
    """Review-tier CANDIDATE :Entity operations (Neo4j ``CandidateRepository``)."""

    def create_candidate(
        self,
        *,
        content: str,
        source: str,
        cluster_id: str,
        label: str,
        kind: str = "memory",
        candidate_type: str = "other",
        type: str = "SEMANTIC",
        evidence_strength: str = "REPEATED",
        distinct_sessions: int = 0,
        first_seen: str | None = None,
        last_seen: str | None = None,
        notes: list[str] | None = None,
        source_confidence: float = 0.5,
        namespace: str | None = None,
    ) -> dict[str, Any]: ...

    def promote_candidate(
        self,
        uuid: str,
        *,
        namespace: str | None = None,
        name_embedding: list[float] | None = None,
    ) -> bool: ...

    def reject_candidate(self, uuid: str, *, namespace: str | None = None) -> bool: ...

    def list_candidates(
        self, *, source: str | None = None, limit: int = 100, namespace: str | None = None
    ) -> list[dict[str, Any]]: ...

    def fetch_candidate(
        self, uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None: ...


@runtime_checkable
class VerifierRepositoryContract(Protocol):
    """Graph-native verifier binding operations (Neo4j ``VerifierRepository``)."""

    def upsert_verifier(
        self,
        *,
        kind: str,
        params: dict[str, Any],
        register_subject: str,
        register_counter: str,
        namespace: str = "agent-status",
    ) -> str: ...

    def link_reference(self, *, belief_uuid: str, register_uuid: str) -> bool: ...

    def list_verifiers(self) -> list[dict[str, Any]]: ...

    def ensure_verified_edge(self, *, register_uuid: str, verifier_uuid: str) -> bool: ...

    def stamp_verifier(
        self, *, verifier_uuid: str, value: float, display: str, at: str
    ) -> None: ...

    def stamp_probe(self, *, verifier_uuid: str, status: str, at: str) -> None: ...

    def flag_referencing_beliefs(
        self, *, verifier_uuid: str, new_value: float, display: str, at: str
    ) -> int: ...


@runtime_checkable
class TodoRepositoryContract(Protocol):
    """Direct :Todo operations (Neo4j ``TodoRepository``)."""

    def create_todo(
        self,
        *,
        content: str,
        code_ref: str | None = None,
        priority: str = "normal",
        source: str = "claude-code",
        episode_uuid: str | None = None,
        structure_project: str | None = None,
        due_date: str | None = None,
        namespace: str | None = None,
    ) -> dict[str, Any]: ...

    def link_memory_to_todo(
        self, memory_uuid: str, todo_uuid: str, relation: str
    ) -> dict[str, Any]: ...

    def todo_inbound_links(self, todo_uuid: str) -> list[dict[str, Any]]: ...

    def resolve_todo(self, todo_uuid: str, memory_uuid: str) -> dict[str, Any]: ...

    def reopen_todo(self, todo_uuid: str, memory_uuid: str) -> dict[str, Any]: ...

    def supersede_todo(self, old_uuid: str, new_uuid: str) -> dict[str, Any]: ...

    def todo_supersession(
        self, todo_uuid: str, namespaces: list[str] | None = None
    ) -> dict[str, Any]: ...

    def close_todo(self, uuid: str) -> bool: ...

    def delete_todo(self, uuid: str) -> bool: ...

    def list_todos(
        self,
        *,
        status: str = "open",
        limit: int = 50,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def get_todo(
        self, uuid: str, *, namespace: str | None = None
    ) -> dict[str, Any] | None: ...

    def search_by_query(
        self,
        query: str,
        *,
        limit: int = 3,
        namespace: str | None = None,
    ) -> list[dict[str, Any]]: ...

    def close_stale_todos(
        self,
        *,
        older_than_days: int = 60,
        dry_run: bool = True,
        namespace: str | None = None,
    ) -> dict[str, Any]: ...


@runtime_checkable
class ViewProjectionRepairRepositoryContract(Protocol):
    """View projection repair receipt operations (Neo4j ``ViewProjectionRepairRepository``)."""

    def claim_pending(
        self,
        *,
        owner_id: str,
        limit: int = 25,
        lease_seconds: int = 300,
        namespaces: list[str] | None = None,
        operation_id: str | None = None,
    ) -> list[ViewProjectionRepairClaim]: ...

    def list_scalar_rebuild_subjects(self, namespaces: list[str]) -> list[dict[str, str]]: ...

    def produce_scalar_rebuild_receipts(
        self, *, operation_id: str, targets: list[dict[str, str]]
    ) -> int: ...

    def receipt_status_counts(self, operation_id: str) -> dict[str, int]: ...

    def complete(self, claim: ViewProjectionRepairClaim) -> bool: ...

    def fail(self, claim: ViewProjectionRepairClaim, error: str) -> bool: ...

    def terminal_not_rebuildable(
        self, claim: ViewProjectionRepairClaim, reason: str
    ) -> bool: ...


# Short aliases matching the GraphBackend accessor names, and the
# ``*Protocol`` spelling used elsewhere in the codebase.
CandidatesContract = CandidateRepositoryContract
VerifiersContract = VerifierRepositoryContract
TodosContract = TodoRepositoryContract
ViewProjectionRepairsContract = ViewProjectionRepairRepositoryContract

CandidateRepositoryProtocol = CandidateRepositoryContract
VerifierRepositoryProtocol = VerifierRepositoryContract
TodoRepositoryProtocol = TodoRepositoryContract
ViewProjectionRepairRepositoryProtocol = ViewProjectionRepairRepositoryContract
