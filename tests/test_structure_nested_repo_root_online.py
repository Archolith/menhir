"""A nested repository links to the project bound at that folder, on both graph engines.

The folder's basename is not an identity: an unrelated bound project may share it, a child
may be indexed under another name, and a remote umbrella's child lives on the remote host.
Run with ``pytest --run-online``.
"""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest

from menhir.infrastructure import structure_publication
from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter
from menhir.infrastructure.project_identity_binding import (
    binding_host,
    nested_links_wrong,
    remote_host,
    resolve_nested_repos,
    root_key_for,
)
from menhir.infrastructure.project_scanner import ProjectScanner
from menhir.infrastructure.structure_write_fence import IdentityClaim, StaleStructureScan

pytestmark = [pytest.mark.online]


@pytest.fixture(params=["neo4j", "falkor"])
def engine_repo(request, tmp_path):
    if request.param == "neo4j":
        yield request.getfixturevalue("test_neo4j_repo")
        return
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor import FalkorLiteRepository

    repo = FalkorLiteRepository(tmp_path / "nested-root.rdb")
    try:
        yield repo
    finally:
        repo.close()


def _write_file(root: Path, rel: str, content: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _nested_repo(root: Path, rel: str) -> None:
    (root / rel / ".git").mkdir(parents=True, exist_ok=True)


def _bind(engine: Any, project_id: str, root: str | Path, *, host: str | None = None) -> None:
    engine.execute(
        """CREATE (p:ProjectIdentity {project_id: $id, state: 'bound', bound_host: $host,
        root_key: $root_key, claim_generation: 1, canonical_root_path: $root})""",
        {
            "id": project_id,
            "root": str(root),
            "root_key": root_key_for(str(root)),
            "host": host or binding_host(),
        },
    )


def _seed_project_row(engine: Any, name: str, project_id: str) -> None:
    engine.execute(
        "CREATE (n:Entity) SET n = $props",
        {
            "props": {
                "uuid": str(uuid.uuid4()),
                "name": name,
                "structure_project": name,
                "structure_project_id": project_id,
                "structure_path": ".",
                "structure_role": "project",
                "identity_source": "direct",
            }
        },
    )


def _project_props(engine: Any, name: str, project_id: str) -> dict[str, Any] | None:
    rows = engine.execute(
        "MATCH (n:Entity {structure_project: $name, structure_project_id: $id, "
        "structure_path: '.', structure_role: 'project'}) RETURN properties(n) AS props",
        {"name": name, "id": project_id},
    )
    return rows[0]["props"] if rows else None


def _claim(project_id: str, root: str | Path, *, host: str | None = None) -> IdentityClaim:
    return IdentityClaim(
        project_id=project_id,
        root_key=root_key_for(str(root)),
        generation=1,
        host=host or binding_host(),
    )


def _publish(engine: Any, root: Path, name: str, claim: IdentityClaim) -> None:
    adapter = MemoryGraphAdapter(engine)
    scan = ProjectScanner().scan(root, name=name)
    scan.project_id = claim.project_id
    scan.identity_generation = claim.generation
    scan.scan_generation = adapter.begin_structure_scan(claim)
    adapter.write_project_structure(scan, "s", "u", host=claim.host)


def _contains_repo_edges(engine: Any, umbrella: str) -> list[tuple[str | None, str | None]]:
    rows = engine.execute(
        "MATCH (p:Entity {structure_project: $p, structure_role: 'project'})"
        "-[r:CONTAINS_REPO]->(child:Entity {structure_role: 'project'}) "
        "RETURN child.structure_project AS child, r.rel_path AS rel_path",
        {"p": umbrella},
    )
    return sorted(
        ((row["child"], row["rel_path"]) for row in rows),
        key=lambda edge: (str(edge[0]), edge[1] or ""),
    )


def _project_rows_digest(engine: Any, name: str) -> str | None:
    rows = engine.execute(
        "MATCH (n:Entity {structure_project: $name, structure_path: '.', structure_role: 'project'}) "
        "RETURN n.project_rows_digest AS digest",
        {"name": name},
    )
    return rows[0]["digest"] if rows else None


def test_an_unrelated_bound_project_with_the_folder_name_is_not_linked(
    engine_repo, tmp_path
) -> None:
    suffix = uuid.uuid4().hex[:8]
    base = f"utils-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    unrelated_id = f"unrelated-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    other_root = (tmp_path / f"other-{suffix}").resolve()
    rel = f"apps/{base}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)
    _bind(engine_repo, unrelated_id, other_root)
    _seed_project_row(engine_repo, base, unrelated_id)
    before = _project_props(engine_repo, base, unrelated_id)
    assert before is not None

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _project_props(engine_repo, base, unrelated_id) == before
    assert _contains_repo_edges(engine_repo, umbrella) == [(f"{umbrella}/{rel}", rel)]


def test_a_child_bound_under_another_name_is_linked_and_keeps_its_name(
    engine_repo, tmp_path
) -> None:
    suffix = uuid.uuid4().hex[:8]
    base = f"folder-{suffix}"
    child_name = f"child-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    child_id = f"child-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    rel = f"apps/{base}"
    child_root = umbrella_root / rel
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)
    _bind(engine_repo, child_id, child_root)
    _seed_project_row(engine_repo, child_name, child_id)
    before = _project_props(engine_repo, child_name, child_id)
    assert before is not None

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _contains_repo_edges(engine_repo, umbrella) == [(child_name, rel)]
    assert _project_props(engine_repo, child_name, child_id) == before


def test_a_pre_existing_wrong_link_is_replaced_by_one_link(engine_repo, tmp_path) -> None:
    suffix = uuid.uuid4().hex[:8]
    base = f"folder-{suffix}"
    child_name = f"child-{suffix}"
    wrong_name = f"wrong-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    child_id = f"child-id-{suffix}"
    wrong_id = f"wrong-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    rel = f"apps/{base}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)
    _bind(engine_repo, child_id, umbrella_root / rel)
    _seed_project_row(engine_repo, umbrella, umbrella_id)
    _seed_project_row(engine_repo, child_name, child_id)
    _seed_project_row(engine_repo, wrong_name, wrong_id)
    engine_repo.execute(
        "MATCH (p:Entity {structure_project: $p, structure_path: '.', structure_role: 'project'}), "
        "(w:Entity {structure_project: $w, structure_path: '.', structure_role: 'project'}) "
        "CREATE (p)-[:CONTAINS_REPO {rel_path: $rel}]->(w)",
        {"p": umbrella, "w": wrong_name, "rel": rel},
    )

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _contains_repo_edges(engine_repo, umbrella) == [(child_name, rel)]


def test_a_remote_umbrella_links_its_remote_child_not_a_local_project(
    engine_repo, tmp_path
) -> None:
    suffix = uuid.uuid4().hex[:8]
    remote = remote_host(f"laptop-{suffix}")
    base = f"folder-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    remote_child_name = f"remote-child-{suffix}"
    remote_child_id = f"remote-child-id-{suffix}"
    local_name = f"local-project-{suffix}"
    local_id = f"local-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    rel = f"vendors/{base}"
    child_root = umbrella_root / rel
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root, host=remote)
    _bind(engine_repo, remote_child_id, child_root, host=remote)
    _bind(engine_repo, local_id, child_root, host=binding_host())
    _seed_project_row(engine_repo, remote_child_name, remote_child_id)
    _seed_project_row(engine_repo, local_name, local_id)

    _publish(
        engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root, host=remote)
    )

    assert _contains_repo_edges(engine_repo, umbrella) == [(remote_child_name, rel)]


def test_a_folder_by_folder_save_links_the_child_bound_under_another_name(
    engine_repo, tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(structure_publication, "STEP_COST_KB", 30)
    suffix = uuid.uuid4().hex[:8]
    base = f"folder-{suffix}"
    child_name = f"child-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    child_id = f"child-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    rel = f"apps/{base}"
    child_root = umbrella_root / rel
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _write_file(umbrella_root, "main.py", "def main():\n    return 1\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)
    _bind(engine_repo, child_id, child_root)
    _seed_project_row(engine_repo, child_name, child_id)

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _contains_repo_edges(engine_repo, umbrella) == [(child_name, rel)]


def _links_wrong(
    engine: Any, umbrella: str, umbrella_root: Path, rel: str, *, host: str | None = None
) -> bool:
    targets = resolve_nested_repos(
        engine, str(umbrella_root), [rel], host=host or binding_host()
    )
    return nested_links_wrong(engine, umbrella, targets)


def test_t3_an_unchanged_umbrella_relinks_after_its_child_is_bound_and_scanned(
    engine_repo, tmp_path
) -> None:
    suffix = uuid.uuid4().hex[:8]
    base = f"folder-{suffix}"
    child_name = f"child-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    child_id = f"child-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    rel = f"apps/{base}"
    child_root = umbrella_root / rel
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _nested_repo(umbrella_root, rel)
    subprocess.run(["git", "init", "-q", str(child_root)], check=True)  # the child is scanned
    _write_file(child_root, "pyproject.toml", "[project]\nname='child'\n")
    _bind(engine_repo, umbrella_id, umbrella_root)

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))
    assert _contains_repo_edges(engine_repo, umbrella) == [(base, rel)]

    _bind(engine_repo, child_id, child_root)
    _publish(engine_repo, child_root, child_name, _claim(child_id, child_root))
    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _contains_repo_edges(engine_repo, umbrella) == [(child_name, rel)]


def test_an_unchanged_folder_by_folder_save_still_replaces_a_wrong_link(
    engine_repo, tmp_path, monkeypatch
) -> None:
    """The project rows digest matches on the second save, so only the link check writes them."""
    monkeypatch.setattr(structure_publication, "STEP_COST_KB", 30)
    suffix = uuid.uuid4().hex[:8]
    base = f"folder-{suffix}"
    child_name = f"child-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    child_id = f"child-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    rel = f"apps/{base}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _write_file(umbrella_root, "main.py", "def main():\n    return 1\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))
    assert _contains_repo_edges(engine_repo, umbrella) == [(base, rel)]
    digest = _project_rows_digest(engine_repo, umbrella)
    assert digest

    _bind(engine_repo, child_id, umbrella_root / rel)
    _seed_project_row(engine_repo, child_name, child_id)
    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _project_rows_digest(engine_repo, umbrella) == digest
    assert _contains_repo_edges(engine_repo, umbrella) == [(child_name, rel)]


def _set_conflicted(engine: Any, project_id: str) -> None:
    engine.execute(
        "MATCH (p:ProjectIdentity {project_id: $id}) SET p.state = 'conflicted'",
        {"id": project_id},
    )


def test_a_conflicted_child_keeps_its_link(engine_repo, tmp_path) -> None:
    suffix = uuid.uuid4().hex[:8]
    child_name = f"child-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    child_id = f"child-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    rel = f"apps/folder-{suffix}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)
    _bind(engine_repo, child_id, umbrella_root / rel)
    _seed_project_row(engine_repo, child_name, child_id)
    _set_conflicted(engine_repo, child_id)

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _contains_repo_edges(engine_repo, umbrella) == [(child_name, rel)]
    assert _links_wrong(engine_repo, umbrella, umbrella_root, rel) is False


def test_an_unrelated_conflicted_project_with_the_folder_name_is_not_linked(
    engine_repo, tmp_path
) -> None:
    suffix = uuid.uuid4().hex[:8]
    base = f"utils-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    unrelated_id = f"unrelated-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    rel = f"apps/{base}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)
    _bind(engine_repo, unrelated_id, (tmp_path / f"other-{suffix}").resolve())
    _seed_project_row(engine_repo, base, unrelated_id)
    _set_conflicted(engine_repo, unrelated_id)

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _contains_repo_edges(engine_repo, umbrella) == [(f"{umbrella}/{rel}", rel)]


def test_a_symlinked_nested_repository_links_to_the_checkout_it_points_at(
    engine_repo, tmp_path
) -> None:
    suffix = uuid.uuid4().hex[:8]
    child_name = f"child-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    child_id = f"child-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    checkout = (tmp_path / f"elsewhere-{suffix}").resolve()
    rel = f"folder-{suffix}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    (checkout / ".git").mkdir(parents=True)
    try:
        (umbrella_root / rel).symlink_to(checkout, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    _bind(engine_repo, umbrella_id, umbrella_root)
    _bind(engine_repo, child_id, checkout)
    _seed_project_row(engine_repo, child_name, child_id)

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _contains_repo_edges(engine_repo, umbrella) == [(child_name, rel)]


def test_a_folder_replaced_by_a_link_moves_to_the_checkout_it_points_at(
    engine_repo, tmp_path
) -> None:
    suffix = uuid.uuid4().hex[:8]
    child_name = f"child-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    stale_id = f"a-stale-id-{suffix}"
    child_id = f"b-child-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    checkout = (tmp_path / f"elsewhere-{suffix}").resolve()
    rel = f"folder-{suffix}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    (checkout / ".git").mkdir(parents=True)
    try:
        (umbrella_root / rel).symlink_to(checkout, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    _bind(engine_repo, umbrella_id, umbrella_root)
    # The clone that used to sit in the folder: still bound there, and named like it.
    _bind(engine_repo, stale_id, umbrella_root / rel)
    _seed_project_row(engine_repo, rel, stale_id)
    _bind(engine_repo, child_id, checkout)

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))
    assert _contains_repo_edges(engine_repo, umbrella) == [(f"{umbrella}/{rel}", rel)]

    _seed_project_row(engine_repo, child_name, child_id)

    def links_wrong() -> bool:
        targets = resolve_nested_repos(
            engine_repo, str(umbrella_root), [rel], host=binding_host()
        )
        return nested_links_wrong(engine_repo, umbrella, targets)

    assert links_wrong()
    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _contains_repo_edges(engine_repo, umbrella) == [(child_name, rel)]
    assert not links_wrong()


def test_t5_an_unrelated_publish_over_a_placeholder_moves_the_umbrella_link_out(
    engine_repo, tmp_path
) -> None:
    suffix = uuid.uuid4().hex[:8]
    base = f"utils-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    unrelated_id = f"unrelated-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    other_root = (tmp_path / f"other-{suffix}").resolve()
    rel = f"apps/{base}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _write_file(other_root, "pyproject.toml", "[project]\nname='unrelated'\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)
    _bind(engine_repo, unrelated_id, other_root)

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))
    assert _contains_repo_edges(engine_repo, umbrella) == [(base, rel)]

    _publish(engine_repo, other_root, base, _claim(unrelated_id, other_root))
    row = _project_props(engine_repo, base, unrelated_id)
    assert row is not None and row["identity_source"] == "inferred"

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))
    assert _contains_repo_edges(engine_repo, umbrella) == [(f"{umbrella}/{rel}", rel)]


def test_t8_predicate_is_false_after_linking_a_child(engine_repo, tmp_path) -> None:
    suffix = uuid.uuid4().hex[:8]
    base = f"folder-{suffix}"
    child_name = f"child-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    child_id = f"child-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    rel = f"apps/{base}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)
    _bind(engine_repo, child_id, umbrella_root / rel)
    _seed_project_row(engine_repo, child_name, child_id)

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _contains_repo_edges(engine_repo, umbrella) == [(child_name, rel)]
    assert _links_wrong(engine_repo, umbrella, umbrella_root, rel) is False


def test_t8_predicate_is_false_after_a_placeholder_under_the_folder_name(
    engine_repo, tmp_path
) -> None:
    suffix = uuid.uuid4().hex[:8]
    base = f"folder-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    rel = f"apps/{base}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _contains_repo_edges(engine_repo, umbrella) == [(base, rel)]
    assert _links_wrong(engine_repo, umbrella, umbrella_root, rel) is False


def test_t8_predicate_is_false_after_a_qualified_placeholder(engine_repo, tmp_path) -> None:
    suffix = uuid.uuid4().hex[:8]
    base = f"utils-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    unrelated_id = f"unrelated-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    other_root = (tmp_path / f"other-{suffix}").resolve()
    rel = f"apps/{base}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)
    _bind(engine_repo, unrelated_id, other_root)
    _seed_project_row(engine_repo, base, unrelated_id)

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _contains_repo_edges(engine_repo, umbrella) == [(f"{umbrella}/{rel}", rel)]
    assert _links_wrong(engine_repo, umbrella, umbrella_root, rel) is False


def test_t8_predicate_is_false_for_a_bound_child_with_no_row_yet(
    engine_repo, tmp_path
) -> None:
    suffix = uuid.uuid4().hex[:8]
    base = f"folder-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    child_id = f"child-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    rel = f"apps/{base}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)
    _bind(engine_repo, child_id, umbrella_root / rel)

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _contains_repo_edges(engine_repo, umbrella) == [(base, rel)]
    assert _links_wrong(engine_repo, umbrella, umbrella_root, rel) is False


def test_t8_predicate_is_false_for_a_same_root_bound_on_another_host(
    engine_repo, tmp_path
) -> None:
    suffix = uuid.uuid4().hex[:8]
    base = f"folder-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    remote_child_id = f"remote-child-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    rel = f"apps/{base}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)
    _bind(
        engine_repo, remote_child_id, umbrella_root / rel,
        host=remote_host(f"laptop-{suffix}"),
    )
    _seed_project_row(engine_repo, base, remote_child_id)

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _contains_repo_edges(engine_repo, umbrella) == [(base, rel)]
    assert _links_wrong(engine_repo, umbrella, umbrella_root, rel) is False


def test_a_bound_child_without_a_row_qualifies_instead_of_the_unrelated_holder(
    engine_repo, tmp_path
) -> None:
    suffix = uuid.uuid4().hex[:8]
    base = f"utils-{suffix}"
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    child_id = f"child-id-{suffix}"
    unrelated_id = f"unrelated-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    other_root = (tmp_path / f"other-{suffix}").resolve()
    rel = f"apps/{base}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)
    _bind(engine_repo, child_id, umbrella_root / rel)
    _bind(engine_repo, unrelated_id, other_root)
    _seed_project_row(engine_repo, base, unrelated_id)
    before = _project_props(engine_repo, base, unrelated_id)
    assert before is not None

    _publish(engine_repo, umbrella_root, umbrella, _claim(umbrella_id, umbrella_root))

    assert _contains_repo_edges(engine_repo, umbrella) == [(f"{umbrella}/{rel}", rel)]
    assert _project_props(engine_repo, base, unrelated_id) == before
    assert _links_wrong(engine_repo, umbrella, umbrella_root, rel) is False



def test_a_refused_nested_repo_publish_writes_nothing_and_leaves_the_engine_up(
    engine_repo, tmp_path
) -> None:
    """FalkorDB used to crash on a vetoed command whose steps hold a nested CALL with UNION."""
    suffix = uuid.uuid4().hex[:8]
    umbrella = f"umbrella-{suffix}"
    umbrella_id = f"umbrella-id-{suffix}"
    umbrella_root = (tmp_path / f"umbrella-{suffix}").resolve()
    rel = f"apps/child-{suffix}"
    _write_file(umbrella_root, "pyproject.toml", "[project]\nname='umbrella'\n")
    _nested_repo(umbrella_root, rel)
    _bind(engine_repo, umbrella_id, umbrella_root)
    claim = _claim(umbrella_id, umbrella_root)
    adapter = MemoryGraphAdapter(engine_repo)
    scan = ProjectScanner().scan(umbrella_root, name=umbrella)
    scan.project_id = claim.project_id
    scan.identity_generation = claim.generation
    scan.scan_generation = adapter.begin_structure_scan(claim)
    adapter.begin_structure_scan(claim)  # a newer scan makes this one stale

    with pytest.raises(StaleStructureScan):
        adapter.write_project_structure(scan, "s", "u", host=claim.host)

    assert engine_repo.execute("RETURN 1 AS up") == [{"up": 1}]
    assert _contains_repo_edges(engine_repo, umbrella) == []
