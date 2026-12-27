"""The first part of the namespace-erase predicate, in a module that imports no repository.

``memory_queries_core`` builds the delete predicates from it, and the erased-key recording
selects with it. The recording hangs off the fence repository, which ``neo4j`` imports, so it
cannot import ``memory_queries_core``.
"""

from __future__ import annotations

from menhir.domain.namespace import silo_key_cypher

# Single source of truth for what a namespace erase removes directly (over variable `n`, params
# $group_id and $namespace_key). Delete, count and uuid capture all use it so they cannot drift.
# Membership is the normalized silo key (``silo_key_cypher``: coalesce(namespace, group_id, ''),
# trimmed, '' -> 'default'), so legacy rows with namespace NULL/''/'default' belong to the
# default scope exactly as ``tenant_scope_cypher`` spells them, and a NULL namespace never
# compares UNKNOWN against the erased key. $namespace_key is None only for an unscoped count,
# where the namespace terms must contribute nothing (only the $group_id partition counts).
_NAMESPACE_SILO = silo_key_cypher("n")
_NAMESPACE_ERASE_START = f"""n.group_id = $group_id
               OR (n:Episodic AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:TypedAssertion AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:TypedAssertionHead AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:ScalarConsolidationWatermark AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:TurnEvidence AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:EventConsolidationWatermark AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:TypedEventAssertion AND {_NAMESPACE_SILO} = $namespace_key)
               OR (n:DerivedRederiveRepair AND {_NAMESPACE_SILO} = $namespace_key)"""
