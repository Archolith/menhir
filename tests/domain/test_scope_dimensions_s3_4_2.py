"""S3.4.2/F06: scope_conflict coverage for the project/branch/namespace dimensions. Offline."""

from __future__ import annotations

import dataclasses

import pytest

from menhir.domain.scope import SCOPE_DIMENSIONS, MemoryScope, scope_conflict


@pytest.mark.parametrize("dim", SCOPE_DIMENSIONS)
def test_each_dimension_conflicts_when_set_on_both_sides_and_differs(dim: str) -> None:
    q = MemoryScope(**{dim: "a"})
    c = MemoryScope(**{dim: "b"})
    assert scope_conflict(q, c) == (True, (dim,))


@pytest.mark.parametrize("dim", ("repo", "project", "branch"))
@pytest.mark.parametrize("missing", [None, ""])
def test_unset_or_empty_non_namespace_dimension_never_conflicts(dim: str, missing: str | None) -> None:
    assert scope_conflict(MemoryScope(**{dim: "a"}), MemoryScope(**{dim: missing})) == (False, ())
    assert scope_conflict(MemoryScope(**{dim: missing}), MemoryScope(**{dim: "a"})) == (False, ())


def test_omitted_query_namespace_does_not_conflict() -> None:
    assert scope_conflict(MemoryScope(), MemoryScope(namespace="a")) == (False, ())


def test_namespace_comparison_is_case_sensitive() -> None:
    assert scope_conflict(MemoryScope(namespace="T1"), MemoryScope(namespace="t1")) == (True, ("namespace",))


def test_conflicts_reported_in_dimension_order() -> None:
    q = MemoryScope(repo="r", project="p", branch="b", namespace="n")
    c = MemoryScope(repo="r2", project="p2", branch="b2", namespace="n2")
    assert scope_conflict(q, c) == (True, SCOPE_DIMENSIONS)


def test_scope_dimensions_match_memory_scope_fields_and_scope_is_immutable() -> None:
    assert SCOPE_DIMENSIONS == tuple(f.name for f in dataclasses.fields(MemoryScope))
    with pytest.raises(dataclasses.FrozenInstanceError):
        MemoryScope().namespace = "x"  # type: ignore[misc]
