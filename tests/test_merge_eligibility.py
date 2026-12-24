from __future__ import annotations

import pytest

from menhir.domain import merge_eligibility as me
from menhir.infrastructure.cypher_dialect import FALKOR, NEO4J


pytestmark = pytest.mark.unit

# Captured from the pre-refactor ``mutable_eligibility_cypher`` output (byte-identical contract).
_MUTABLE_CYPHER_NEO4J = "coalesce(survivor.is_self, false) = false\n              AND toLower(trim(coalesce(survivor.entity_role, ''))) <> 'self'\n              AND toLower(trim(coalesce(survivor.entity_role, ''))) <> 'inferred_self'\n              AND survivor.self_tier IS NULL\n              AND toUpper(trim(coalesce(survivor.freshness, 'ACTIVE'))) IN $mergeable_freshness\n              AND toUpper(trim(coalesce(survivor.scope, ''))) <> 'PROMOTED'\n              AND toUpper(trim(coalesce(survivor.scope, ''))) IN $mergeable_scopes\n              AND coalesce(survivor.user_flagged, false) = false\n              AND NOT (coalesce(survivor.memory_retired, false) OR (survivor:Entity AND NOT coalesce(survivor.is_view, false) AND NOT coalesce(survivor.is_quantstate, false) AND survivor.view_kind IS NULL AND EXISTS { MATCH (:Episodic)-[:MENTIONS]->(survivor) } AND NOT EXISTS { MATCH (e:Episodic)-[:MENTIONS]->(survivor) WHERE NOT coalesce(e.memory_retired, false) }))\n              AND NOT EXISTS { MATCH (retention_source:Episodic)-[:RETENTION_SOURCE]->(survivor) WHERE coalesce(retention_source.user_flagged, false) AND CASE WHEN coalesce(retention_source.namespace, retention_source.group_id, '') IN ['', 'default'] THEN 'default' ELSE coalesce(retention_source.namespace, retention_source.group_id, '') END = CASE WHEN coalesce(survivor.namespace, survivor.group_id, '') IN ['', 'default'] THEN 'default' ELSE coalesce(survivor.namespace, survivor.group_id, '') END }\n              AND NOT toLower(trim(coalesce(survivor.conflict_status, ''))) IN $protected_conflict_states\n              AND coalesce(absorbed.is_self, false) = false\n              AND toLower(trim(coalesce(absorbed.entity_role, ''))) <> 'self'\n              AND toLower(trim(coalesce(absorbed.entity_role, ''))) <> 'inferred_self'\n              AND absorbed.self_tier IS NULL\n              AND toUpper(trim(coalesce(absorbed.freshness, 'ACTIVE'))) IN $mergeable_freshness\n              AND toUpper(trim(coalesce(absorbed.scope, ''))) <> 'PROMOTED'\n              AND toUpper(trim(coalesce(absorbed.scope, ''))) IN $mergeable_scopes\n              AND coalesce(absorbed.user_flagged, false) = false\n              AND NOT (coalesce(absorbed.memory_retired, false) OR (absorbed:Entity AND NOT coalesce(absorbed.is_view, false) AND NOT coalesce(absorbed.is_quantstate, false) AND absorbed.view_kind IS NULL AND EXISTS { MATCH (:Episodic)-[:MENTIONS]->(absorbed) } AND NOT EXISTS { MATCH (e:Episodic)-[:MENTIONS]->(absorbed) WHERE NOT coalesce(e.memory_retired, false) }))\n              AND NOT EXISTS { MATCH (retention_source:Episodic)-[:RETENTION_SOURCE]->(absorbed) WHERE coalesce(retention_source.user_flagged, false) AND CASE WHEN coalesce(retention_source.namespace, retention_source.group_id, '') IN ['', 'default'] THEN 'default' ELSE coalesce(retention_source.namespace, retention_source.group_id, '') END = CASE WHEN coalesce(absorbed.namespace, absorbed.group_id, '') IN ['', 'default'] THEN 'default' ELSE coalesce(absorbed.namespace, absorbed.group_id, '') END }\n              AND NOT toLower(trim(coalesce(absorbed.conflict_status, ''))) IN $protected_conflict_states\n              AND coalesce(survivor.namespace, survivor.group_id, 'default') = coalesce(absorbed.namespace, absorbed.group_id, 'default')"
_MUTABLE_CYPHER_NATIVE = "coalesce(survivor.is_self, false) = false\n              AND toLower(trim(coalesce(survivor.entity_role, ''))) <> 'self'\n              AND toLower(trim(coalesce(survivor.entity_role, ''))) <> 'inferred_self'\n              AND survivor.self_tier IS NULL\n              AND toUpper(trim(coalesce(survivor.freshness, 'ACTIVE'))) IN $mergeable_freshness\n              AND toUpper(trim(coalesce(survivor.scope, ''))) <> 'PROMOTED'\n              AND toUpper(trim(coalesce(survivor.scope, ''))) IN $mergeable_scopes\n              AND coalesce(survivor.user_flagged, false) = false\n              AND NOT (coalesce(survivor.memory_retired, false) OR (survivor:Entity AND NOT coalesce(survivor.is_view, false) AND NOT coalesce(survivor.is_quantstate, false) AND survivor.view_kind IS NULL AND size([(e:Episodic)-[:MENTIONS]->(survivor) | e]) > 0 AND NOT any(e IN [(e:Episodic)-[:MENTIONS]->(survivor) | e] WHERE NOT coalesce(e.memory_retired, false))))\n              AND NOT any(retention_source IN [(retention_source:Episodic)-[:RETENTION_SOURCE]->(survivor) | retention_source] WHERE coalesce(retention_source.user_flagged, false) AND (CASE WHEN coalesce(retention_source.namespace, retention_source.group_id, '') IN ['', 'default'] THEN 'default' ELSE coalesce(retention_source.namespace, retention_source.group_id, '') END = CASE WHEN coalesce(survivor.namespace, survivor.group_id, '') IN ['', 'default'] THEN 'default' ELSE coalesce(survivor.namespace, survivor.group_id, '') END))\n              AND NOT toLower(trim(coalesce(survivor.conflict_status, ''))) IN $protected_conflict_states\n              AND coalesce(absorbed.is_self, false) = false\n              AND toLower(trim(coalesce(absorbed.entity_role, ''))) <> 'self'\n              AND toLower(trim(coalesce(absorbed.entity_role, ''))) <> 'inferred_self'\n              AND absorbed.self_tier IS NULL\n              AND toUpper(trim(coalesce(absorbed.freshness, 'ACTIVE'))) IN $mergeable_freshness\n              AND toUpper(trim(coalesce(absorbed.scope, ''))) <> 'PROMOTED'\n              AND toUpper(trim(coalesce(absorbed.scope, ''))) IN $mergeable_scopes\n              AND coalesce(absorbed.user_flagged, false) = false\n              AND NOT (coalesce(absorbed.memory_retired, false) OR (absorbed:Entity AND NOT coalesce(absorbed.is_view, false) AND NOT coalesce(absorbed.is_quantstate, false) AND absorbed.view_kind IS NULL AND size([(e:Episodic)-[:MENTIONS]->(absorbed) | e]) > 0 AND NOT any(e IN [(e:Episodic)-[:MENTIONS]->(absorbed) | e] WHERE NOT coalesce(e.memory_retired, false))))\n              AND NOT any(retention_source IN [(retention_source:Episodic)-[:RETENTION_SOURCE]->(absorbed) | retention_source] WHERE coalesce(retention_source.user_flagged, false) AND (CASE WHEN coalesce(retention_source.namespace, retention_source.group_id, '') IN ['', 'default'] THEN 'default' ELSE coalesce(retention_source.namespace, retention_source.group_id, '') END = CASE WHEN coalesce(absorbed.namespace, absorbed.group_id, '') IN ['', 'default'] THEN 'default' ELSE coalesce(absorbed.namespace, absorbed.group_id, '') END))\n              AND NOT toLower(trim(coalesce(absorbed.conflict_status, ''))) IN $protected_conflict_states\n              AND coalesce(survivor.namespace, survivor.group_id, 'default') = coalesce(absorbed.namespace, absorbed.group_id, 'default')"


def _node(
    uuid: str = "n",
    *,
    exists: bool = True,
    ineligible_role: bool = False,
    namespace: str = "default",
    freshness: str | None = None,
    scope: str = "PERSISTENT",
    user_flagged: bool = False,
    conflict_status: str | None = None,
) -> me.NodeSignals:
    return me.NodeSignals(
        uuid=uuid,
        exists=exists,
        ineligible_role=ineligible_role,
        namespace=namespace,
        freshness=freshness,
        scope=scope,
        user_flagged=user_flagged,
        conflict_status=conflict_status,
    )


class TestMergeEligibility:
    def test_mutation_predicate_rechecks_canonical_self_markers(self) -> None:
        predicate = me.mutable_eligibility_cypher(native=False)
        for variable in ("survivor", "absorbed"):
            assert f"coalesce({variable}.is_self, false) = false" in predicate
            assert (
                f"toLower(trim(coalesce({variable}.entity_role, ''))) <> 'self'"
                in predicate
            )

    def test_two_plain_nodes_are_eligible(self) -> None:
        survivor = _node(uuid="s")
        absorbed = _node(uuid="a")
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is True
        assert result.reason_code == me.ELIGIBLE

    def test_null_freshness_is_treated_as_active(self) -> None:
        survivor = _node(uuid="s", freshness=None)
        absorbed = _node(uuid="a", freshness=None)
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is True
        assert result.reason_code == me.ELIGIBLE

    def test_session_scope_is_allowed(self) -> None:
        survivor = _node(uuid="s", scope="SESSION")
        absorbed = _node(uuid="a", scope="SESSION")
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is True
        assert result.reason_code == me.ELIGIBLE

    def test_missing_survivor_vetoes(self) -> None:
        survivor = _node(uuid="s", exists=False)
        absorbed = _node(uuid="a")
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is False
        assert result.reason_code == me.NODE_MISSING

    def test_missing_absorbed_vetoes(self) -> None:
        survivor = _node(uuid="s")
        absorbed = _node(uuid="a", exists=False)
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is False
        assert result.reason_code == me.NODE_MISSING

    def test_same_uuid_vetoes(self) -> None:
        survivor = _node(uuid="x")
        absorbed = _node(uuid="x")
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is False
        assert result.reason_code == me.SAME_UUID

    def test_structural_role_vetoes(self) -> None:
        survivor = _node(uuid="s")
        absorbed = _node(uuid="a", ineligible_role=True)
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is False
        assert result.reason_code == me.INELIGIBLE_ROLE

    def test_namespace_mismatch_vetoes(self) -> None:
        survivor = _node(uuid="s", namespace="proj-a")
        absorbed = _node(uuid="a", namespace="proj-b")
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is False
        assert result.reason_code == me.NAMESPACE_MISMATCH

    def test_namespace_empty_and_default_are_equal(self) -> None:
        survivor = _node(uuid="s", namespace="")
        absorbed = _node(uuid="a", namespace="default")
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is True
        assert result.reason_code == me.ELIGIBLE

    def test_compressed_freshness_vetoes(self) -> None:
        survivor = _node(uuid="s")
        absorbed = _node(uuid="a", freshness="COMPRESSED")
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is False
        assert result.reason_code == me.NON_ACTIVE_FRESHNESS

    def test_gone_freshness_vetoes(self) -> None:
        survivor = _node(uuid="s", freshness="GONE")
        absorbed = _node(uuid="a")
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is False
        assert result.reason_code == me.NON_ACTIVE_FRESHNESS

    def test_promoted_scope_vetoes(self) -> None:
        survivor = _node(uuid="s")
        absorbed = _node(uuid="a", scope="PROMOTED")
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is False
        assert result.reason_code == me.PROMOTED_SCOPE

    def test_user_flagged_vetoes(self) -> None:
        survivor = _node(uuid="s", user_flagged=True)
        absorbed = _node(uuid="a")
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is False
        assert result.reason_code == me.USER_FLAGGED

    def test_pending_conflict_vetoes(self) -> None:
        survivor = _node(uuid="s")
        absorbed = _node(uuid="a", conflict_status="pending_llm_review")
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is False
        assert result.reason_code == me.PROTECTED_CONFLICT

    def test_unresolved_conflict_vetoes(self) -> None:
        survivor = _node(uuid="s", conflict_status="unresolved")
        absorbed = _node(uuid="a")
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is False
        assert result.reason_code == me.PROTECTED_CONFLICT

    def test_resolved_conflict_is_allowed(self) -> None:
        survivor = _node(uuid="s")
        absorbed = _node(uuid="a", conflict_status="resolved")
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is True
        assert result.reason_code == me.ELIGIBLE

    def test_priority_missing_beats_other_vetoes(self) -> None:
        survivor = _node(uuid="s", exists=False)
        absorbed = _node(uuid="a", ineligible_role=True, namespace="other")
        result = me.evaluate(survivor, absorbed)
        assert result.allowed is False
        assert result.reason_code == me.NODE_MISSING

    def test_mutable_eligibility_cypher_matches_captured_literals(self) -> None:
        assert me.mutable_eligibility_cypher(native=False) == _MUTABLE_CYPHER_NEO4J
        assert me.mutable_eligibility_cypher(native=True) == _MUTABLE_CYPHER_NATIVE

    def test_single_node_mutable_cypher_is_the_variable_clauses_without_retention(self) -> None:
        for native, whole in (
            (False, _MUTABLE_CYPHER_NEO4J),
            (True, _MUTABLE_CYPHER_NATIVE),
        ):
            dialect = FALKOR if native else NEO4J
            assert "retention_source" in whole
            without_retention = "\n".join(
                line for line in whole.split("\n") if "retention_source" not in line
            )
            for var in ("survivor", "absorbed"):
                part = me.single_node_mutable_cypher(var, dialect=dialect)
                assert "retention_source" not in part
                assert f"NOT {me.memory_retired_cypher(var, protection_checked_by_caller=True, native=native)}" in part
                assert f"{var}.is_self" in part
            assert me.single_node_mutable_cypher("survivor", dialect=dialect) + (
                "\n              AND " + me.single_node_mutable_cypher("absorbed", dialect=dialect)
            ) == without_retention.rsplit("\n              AND ", 1)[0]
