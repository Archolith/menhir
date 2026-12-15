"""S3.5.2/F02: recent-memory listing scopes with the shared tenant predicate."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from menhir.domain.namespace import tenant_scope_cypher, tenant_scope_params
from menhir.infrastructure.memory_queries import MemoryQueryRepository


@pytest.mark.parametrize("native", [False, True])
def test_recent_memories_uses_tenant_scope_cypher(native):
    neo4j = MagicMock()
    neo4j.execute.return_value = []
    MemoryQueryRepository(neo4j=neo4j)._fetch_recent_memories_impl(
        5, namespace=" tenant-a ", native=native
    )
    cypher, kwargs = neo4j.execute.call_args[0][0], neo4j.execute.call_args[1]
    assert tenant_scope_cypher("n") in cypher
    assert "coalesce(n.namespace, 'default') = $namespace" not in cypher
    for key, value in tenant_scope_params("tenant-a").items():
        assert kwargs["params"][key] == value


@pytest.mark.parametrize("native", [False, True])
def test_recent_memories_and_pins_carry_erased_fence(native):
    from menhir.infrastructure.cypher import EPISODE_NOT_ERASED
    from menhir.infrastructure.memory_queries_flagged import flagged_pin_filter

    neo4j = MagicMock()
    neo4j.execute.return_value = []
    MemoryQueryRepository(neo4j=neo4j)._fetch_recent_memories_impl(5, native=native)
    assert EPISODE_NOT_ERASED in neo4j.execute.call_args[0][0]
    where, _params = flagged_pin_filter("ws", "tenant-a", include_visibility=not native)
    assert EPISODE_NOT_ERASED in where


def test_recent_memories_unscoped_without_namespace():
    neo4j = MagicMock()
    neo4j.execute.return_value = []
    MemoryQueryRepository(neo4j=neo4j)._fetch_recent_memories_impl(5, namespace="   ")
    cypher = neo4j.execute.call_args[0][0]
    assert tenant_scope_cypher("n") not in cypher
