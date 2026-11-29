"""Live acceptance for WorkArtifactRepository.artifact_relationships.

These tests use only the disposable Neo4j supplied by ``test_neo4j_repo``.
The session and fixture guards in conftest refuse a production URI, skip when
the dedicated test instance is unavailable, and empty the scratch graph after
each test.
"""

from __future__ import annotations

import pytest

from menhir.domain.work_artifact import ArtifactType
from menhir.infrastructure.work_artifact_repository import WorkArtifactRepository

pytestmark = [pytest.mark.online]


def _create_artifact(
    repo: WorkArtifactRepository,
    *,
    artifact_uuid: str,
    artifact_type: str,
    title: str,
    namespace: str,
) -> None:
    repo.create_artifact(
        artifact_uuid=artifact_uuid,
        artifact_type=artifact_type,
        title=title,
        namespace=namespace,
    )


def _create_subject(neo4j, *, entity_uuid: str, name: str, namespace: str) -> None:
    neo4j.execute(
        "CREATE (:Entity {uuid: $uuid, name: $name, scope: 'PERSISTENT', "
        "namespace: $namespace})",
        {"uuid": entity_uuid, "name": name, "namespace": namespace},
    )


def _create_todo(neo4j, *, todo_uuid: str, namespace: str) -> None:
    neo4j.execute(
        "CREATE (:Todo {uuid: $uuid, status: 'open', namespace: $namespace})",
        {"uuid": todo_uuid, "namespace": namespace},
    )


@pytest.mark.online
def test_artifact_relationships_returns_real_edges_subjects_and_todos(
    test_neo4j_repo,
) -> None:
    repo = WorkArtifactRepository(test_neo4j_repo)
    namespace = "artifact-relationships-live"
    _create_artifact(
        repo,
        artifact_uuid="report-current",
        artifact_type=ArtifactType.IMPLEMENTATION_REPORT,
        title="Current report",
        namespace=namespace,
    )
    _create_artifact(
        repo,
        artifact_uuid="plan-target",
        artifact_type=ArtifactType.PLAN,
        title="Target plan",
        namespace=namespace,
    )
    _create_artifact(
        repo,
        artifact_uuid="review-source",
        artifact_type=ArtifactType.REVIEW,
        title="Source review",
        namespace=namespace,
    )
    _create_artifact(
        repo,
        artifact_uuid="report-old",
        artifact_type=ArtifactType.IMPLEMENTATION_REPORT,
        title="Old report",
        namespace=namespace,
    )
    assert repo.link_artifacts("report-current", "plan-target", "implements") == {
        "linked": True,
        "relation": "implements",
        "edge_type": "IMPLEMENTS",
    }
    assert repo.link_artifacts("review-source", "report-current", "reviews") == {
        "linked": True,
        "relation": "reviews",
        "edge_type": "REVIEWS",
    }
    assert repo.supersede_artifact("report-current", "report-old")["applied"] is True

    _create_subject(
        test_neo4j_repo,
        entity_uuid="subject-oauth",
        name="OAuth",
        namespace=namespace,
    )
    _create_todo(test_neo4j_repo, todo_uuid="todo-ship", namespace=namespace)
    assert repo.link_subject("report-current", "subject-oauth") == {
        "linked": True,
        "edge_type": "ABOUT",
    }
    assert repo.link_todo("report-current", "todo-ship") == {
        "linked": True,
        "edge_type": "REFERENCES_TODO",
    }

    result = repo.artifact_relationships("report-current")

    assert {
        (row["relation"], row["target_uuid"])
        for row in result["outgoing"]
    } == {
        ("IMPLEMENTS", "plan-target"),
        ("SUPERSEDES", "report-old"),
    }
    assert {
        (row["relation"], row["source_uuid"])
        for row in result["incoming"]
    } == {("REVIEWS", "review-source")}
    assert result["subjects"] == [
        {"entity_uuid": "subject-oauth", "name": "OAuth"}
    ]
    assert result["todos"] == [{"todo_uuid": "todo-ship", "status": "open"}]


@pytest.mark.online
def test_artifact_relationships_returns_empty_groups_for_an_unlinked_artifact(
    test_neo4j_repo,
) -> None:
    repo = WorkArtifactRepository(test_neo4j_repo)
    _create_artifact(
        repo,
        artifact_uuid="artifact-alone",
        artifact_type=ArtifactType.PLAN,
        title="Alone",
        namespace="artifact-relationships-empty",
    )

    assert repo.artifact_relationships("artifact-alone") == {
        "outgoing": [],
        "incoming": [],
        "subjects": [],
        "todos": [],
    }


@pytest.mark.online
def test_artifact_relationships_excludes_unrelated_and_dangling_records(
    test_neo4j_repo,
) -> None:
    repo = WorkArtifactRepository(test_neo4j_repo)
    namespace = "artifact-relationships-dangling"
    _create_artifact(
        repo,
        artifact_uuid="artifact-under-test",
        artifact_type=ArtifactType.PLAN,
        title="Under test",
        namespace=namespace,
    )
    _create_artifact(
        repo,
        artifact_uuid="unrelated-a",
        artifact_type=ArtifactType.REVIEW,
        title="Unrelated A",
        namespace=namespace,
    )
    _create_artifact(
        repo,
        artifact_uuid="unrelated-b",
        artifact_type=ArtifactType.PLAN,
        title="Unrelated B",
        namespace=namespace,
    )
    assert repo.link_artifacts("unrelated-a", "unrelated-b", "reviews")["linked"] is True

    test_neo4j_repo.execute(
        """
        MATCH (a:WorkArtifact {artifact_uuid: $uuid})
        CREATE (a)-[:IMPLEMENTS]->(:WorkArtifact {title: 'missing target identity'})
        CREATE (:WorkArtifact {title: 'missing source identity'})-[:REVIEWS]->(a)
        CREATE (a)-[:ABOUT]->(:Entity {name: 'missing subject identity'})
        CREATE (a)-[:REFERENCES_TODO]->(:Todo {status: 'open'})
        """,
        {"uuid": "artifact-under-test"},
    )

    assert repo.artifact_relationships("artifact-under-test") == {
        "outgoing": [],
        "incoming": [],
        "subjects": [],
        "todos": [],
    }


@pytest.mark.online
def test_artifact_relationships_does_not_expose_refused_cross_namespace_links(
    test_neo4j_repo,
) -> None:
    repo = WorkArtifactRepository(test_neo4j_repo)
    _create_artifact(
        repo,
        artifact_uuid="plan-alpha",
        artifact_type=ArtifactType.PLAN,
        title="Alpha plan",
        namespace="alpha",
    )
    _create_artifact(
        repo,
        artifact_uuid="review-alpha",
        artifact_type=ArtifactType.REVIEW,
        title="Alpha review",
        namespace="alpha",
    )
    _create_artifact(
        repo,
        artifact_uuid="review-beta",
        artifact_type=ArtifactType.REVIEW,
        title="Beta review",
        namespace="beta",
    )
    assert repo.link_artifacts("review-alpha", "plan-alpha", "reviews")["linked"] is True
    refused = repo.link_artifacts("review-beta", "plan-alpha", "reviews")
    assert refused == {
        "linked": False,
        "reason": "namespace_incompatible",
        "relation": "reviews",
    }

    _create_todo(test_neo4j_repo, todo_uuid="todo-alpha", namespace="alpha")
    _create_todo(test_neo4j_repo, todo_uuid="todo-beta", namespace="beta")
    assert repo.link_todo("plan-alpha", "todo-alpha")["linked"] is True
    assert repo.link_todo("plan-alpha", "todo-beta") == {
        "linked": False,
        "reason": "todo_not_found_or_namespace_incompatible",
    }

    result = repo.artifact_relationships("plan-alpha")

    assert {
        (row["relation"], row["source_uuid"])
        for row in result["incoming"]
    } == {("REVIEWS", "review-alpha")}
    assert result["outgoing"] == []
    assert result["subjects"] == []
    assert result["todos"] == [{"todo_uuid": "todo-alpha", "status": "open"}]
