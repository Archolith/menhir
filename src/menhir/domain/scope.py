"""Memory scope identity for self/non-self tolerance (belief-layer.md SelfToleranceGate).

A retrieved memory belongs to a place in the codebase: a repo, a project, a branch, a
namespace. A query is asked in a place too. When those disagree, the memory is "non-self"
for this query — an old-branch memory, another repo's memory, the same filename in a
different project — and must not enter the current-truth context. The ScopeWarden
(domain/warden.py) is the guard; this module is its pure conflict check.

This ``MemoryScope`` is identity scope (where the memory lives) and is DISTINCT from
``NodeScope`` (SESSION/PERSISTENT/CANDIDATE), which is the lifecycle/review tier. A memory
has both: a lifecycle tier and an identity scope.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from menhir.domain.namespace import effective_memory_namespace, optional_recall_namespace

# The scope dimensions, in the order conflicts are reported. Each is a hard self/non-self
# axis: set on both sides and differing => wrong scope.
SCOPE_DIMENSIONS: tuple[str, ...] = ("repo", "project", "branch", "namespace")


@dataclass(frozen=True)
class MemoryScope:
    """Where a memory (or a query) lives. Any dimension may be unspecified (None)."""

    repo: str | None = None
    project: str | None = None
    branch: str | None = None
    namespace: str | None = None

    @classmethod
    def from_candidate_metadata(cls, metadata: Mapping[str, object]) -> MemoryScope:
        return cls(
            repo=_identity_axis(metadata.get("repo")),
            project=_identity_axis(metadata.get("project")),
            branch=_identity_axis(metadata.get("branch")),
            namespace=effective_memory_namespace(metadata.get("namespace"), metadata.get("group_id")),
        )


def _identity_axis(value: object) -> str | None:
    # Outside the namespace axis, only nonempty strings are scope identities.
    return value if isinstance(value, str) and value else None


def _scope_values(
    query: MemoryScope, candidate: MemoryScope, dimension: str,
) -> tuple[str | None, str | None]:
    if dimension == "namespace":
        return optional_recall_namespace(query.namespace), effective_memory_namespace(candidate.namespace)
    return _identity_axis(getattr(query, dimension)), _identity_axis(getattr(candidate, dimension))


def scope_shared(query: MemoryScope, candidate: MemoryScope) -> bool:
    """Whether any known query identity matches the candidate's corresponding identity."""
    return any(
        query_value is not None and query_value == candidate_value
        for query_value, candidate_value in (_scope_values(query, candidate, dim) for dim in SCOPE_DIMENSIONS)
    )


def scope_conflict(query: MemoryScope, candidate: MemoryScope) -> tuple[bool, tuple[str, ...]]:
    """Return (is_conflict, conflicting_dimensions).

    Repo, project and branch conflict only when both identities are known and differ.
    Namespace is directional: an unscoped query does not constrain it, but an explicit
    query scope requires a matching, verified memory scope. Blank is the explicit default.
    """
    conflicting: list[str] = []
    for dim in SCOPE_DIMENSIONS:
        q, c = _scope_values(query, candidate, dim)
        if q is not None and q != c and (dim == "namespace" or c is not None):
            conflicting.append(dim)
    return (bool(conflicting), tuple(conflicting))
