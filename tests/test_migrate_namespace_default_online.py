"""The legacy namespace migration keeps a node in the namespace its group names (#1324)."""

from __future__ import annotations

import pytest

from scripts.migrate_namespace_default import FILL_NAMESPACE_CYPHER


@pytest.mark.online
def test_a_missing_namespace_is_taken_from_the_group(test_neo4j_repo) -> None:
    test_neo4j_repo.execute(
        "CREATE (:Episodic {uuid: 'grouped', group_id: ' team '}), "
        "(:Episodic {uuid: 'blank', group_id: '  '}), (:Episodic {uuid: 'none'}), "
        "(:Episodic {uuid: 'set', namespace: 'kept', group_id: 'team'})"
    )
    assert test_neo4j_repo.execute(FILL_NAMESPACE_CYPHER)[0]["c"] == 3
    rows = test_neo4j_repo.execute("MATCH (n:Episodic) RETURN n.uuid AS u, n.namespace AS ns")
    assert {row["u"]: row["ns"] for row in rows} == {
        "grouped": "team", "blank": "default", "none": "default", "set": "kept",
    }
