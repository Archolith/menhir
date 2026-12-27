"""Native schema shape and startup refusal contracts."""

import sys

import pytest

from menhir.infrastructure import falkor_schema as schema
from menhir.infrastructure.falkor import FalkorLiteRepository
from menhir.infrastructure.schema import (
    PHASE_ONE_REQUIRED_CONSTRAINTS,
    PHASE_ONE_REQUIRED_INDEXES,
)


def _indexes():
    rows = {}
    for label, properties, kind in (*schema.INDEXES.values(), ("Entity", ("ss_view_key_current",), "RANGE")):
        row = rows.setdefault(label, {"label": label, "entitytype": "NODE", "status": "OPERATIONAL", "types": {}})
        for prop in properties:
            row["types"].setdefault(prop, []).append(kind)
    return list(rows.values())


def _constraints():
    return [
        {
            "label": label,
            "properties": list(properties),
            "type": "UNIQUE",
            "entitytype": "NODE",
            "status": "OPERATIONAL",
        }
        for label, properties in schema.UNIQUE_NODES
    ]


def test_native_mapping_covers_the_existing_phase_one_contract():
    assert set(schema.INDEXES) | {row[0] for row in PHASE_ONE_REQUIRED_CONSTRAINTS} == set(PHASE_ONE_REQUIRED_INDEXES)
    assert schema._indexes_ready(_indexes(), schema._requirements(True))
    assert schema._constraints_ready(_constraints())


def test_startup_covers_every_scalar_index_on_a_label_it_already_indexes():
    """An index added to such a label while saves run can lose their links (#1633)."""
    startup_labels = {row[0] for row in schema.INDEXES.values()} | {row[0] for row in schema.UNIQUE_NODES}
    needed = {(label, props) for label, props, _ in schema.SCALAR_RULES.values() if label in startup_labels}
    startup = schema._startup_scalar_indexes()

    assert ("Entity", ("ss_view_key_current",), "RANGE") in startup
    assert {(label, props) for label, props, _ in startup} == needed
    assert {kind for _, _, kind in startup} == {"RANGE"}


@pytest.mark.parametrize(
    "field,value",
    [
        ("status", "PENDING"),
        ("status", "FAILED"),
        ("entitytype", "RELATIONSHIP"),
        ("type", "RANGE"),
        ("properties", ["wrong_property"]),
        ("label", "WrongLabel"),
    ],
)
def test_constraint_requires_enforcement_and_exact_semantic_shape(field, value):
    rows = _constraints()
    rows[0][field] = value
    assert not schema._constraints_ready(rows)


def test_range_does_not_substitute_for_graphiti_fulltext():
    rows = _indexes()
    episodic = next(row for row in rows if row["label"] == "Episodic")
    episodic["types"]["content"] = ["RANGE"]
    assert not schema._indexes_ready(rows, schema._requirements(True))
    assert schema._indexes_ready(rows, schema._requirements(False))


def test_pending_index_is_not_ready():
    rows = _indexes()
    rows[0]["status"] = "UNDER CONSTRUCTION"
    assert not schema._indexes_ready(rows, schema._requirements(False))


def test_composite_uniqueness_property_order_is_not_a_different_constraint():
    rows = _constraints()
    for row in rows:
        row["properties"] = list(reversed(row["properties"]))
    assert schema._constraints_ready(rows)


def test_completed_ddl_does_not_hide_incomplete_data_backfill(tmp_path, monkeypatch):
    repo = FalkorLiteRepository(tmp_path / "graph.rdb")

    def execute(query, *args, **kwargs):
        if query == "CALL db.indexes()":
            return _indexes()
        if query == "CALL db.constraints()":
            return _constraints()
        return [{"stale": 1}]

    monkeypatch.setattr(repo, "execute", execute)
    assert not schema.phase_one_schema_ready(repo)


@pytest.mark.online
def test_duplicate_existing_data_refuses_native_bootstrap(tmp_path):
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.memory_graph_adapter import MemoryGraphAdapter

    repo = FalkorLiteRepository(tmp_path / "duplicate.rdb")
    adapter = MemoryGraphAdapter(repo)
    try:
        repo.execute("CREATE (:Episodic {ingest_key:'duplicate'}),(:Episodic {ingest_key:'duplicate'})")
        result = adapter.bootstrap_phase_one()
        assert not result.success and result.failures
        assert not adapter.phase_one_schema_ready(require_graphiti=False)
        assert repo.execute("MATCH (n:Episodic) RETURN count(n) AS count,count(n._menhir_schema_v) AS stamped") == [
            {"count": 2, "stamped": 0}
        ]
    finally:
        repo.close()


def test_scalar_mapping_covers_the_separately_gated_activation_owner():
    from menhir.infrastructure.schema import (
        SCALAR_STATE_REQUIRED_INDEXES,
        get_scalar_state_activation_queries,
    )
    from menhir.infrastructure.schema_ddl import schema_rule_name

    names = {schema_rule_name(q) for q in get_scalar_state_activation_queries() if q.startswith("CREATE ")}
    assert set(schema.SCALAR_RULES) == names
    assert set(SCALAR_STATE_REQUIRED_INDEXES) <= names


def test_bootstrap_phase_one_fails_fast_when_graphiti_indexes_absent(tmp_path, monkeypatch):
    from types import SimpleNamespace

    repo = FalkorLiteRepository(tmp_path / "graph.rdb")
    non_graphiti_indexes = [
        row for row in _indexes() if row["label"] != "Episodic" or "content" not in row["types"]
    ]
    repo._db = SimpleNamespace(
        select_graph=lambda _name: SimpleNamespace(create_node_range_index=lambda *a, **k: None),
        client=SimpleNamespace(execute_command=lambda *a, **k: None),
    )

    def execute(query, *args, **kwargs):
        if query == "CALL db.indexes()":
            return non_graphiti_indexes
        if query == "CALL db.constraints()":
            return _constraints()
        return []

    monkeypatch.setattr(repo, "execute", execute)
    result = schema.bootstrap_phase_one(repo, require_graphiti=True)
    assert not result.success
    assert any("Graphiti-owned Falkor indexes are absent" in msg for msg in result.failures)


def test_existing_falkor_store_missing_resolved_episode_uuid_index_bootstraps_it(tmp_path, monkeypatch):
    from types import SimpleNamespace

    assert schema.INDEXES["episodic_resolved_episode_uuid_idx"] == (
        "Episodic",
        ("resolved_episode_uuid",),
        "RANGE",
    )

    repo = FalkorLiteRepository(tmp_path / "existing.rdb")
    rows_by_label = {row["label"]: row for row in _indexes()}
    for label, props in schema.UNIQUE_NODES:
        row = rows_by_label.setdefault(
            label, {"label": label, "entitytype": "NODE", "status": "OPERATIONAL", "types": {}}
        )
        for prop in props:
            if "RANGE" not in row["types"].setdefault(prop, []):
                row["types"][prop].append("RANGE")
    current_indexes = list(rows_by_label.values())
    rows_by_label["Episodic"]["types"].pop("resolved_episode_uuid")

    created: list[tuple[str, tuple[str, ...]]] = []

    def create_node_range_index(label, *props):
        created.append((label, props))
        row = rows_by_label.setdefault(
            label, {"label": label, "entitytype": "NODE", "status": "OPERATIONAL", "types": {}}
        )
        if row not in current_indexes:
            current_indexes.append(row)
        for prop in props:
            row["types"].setdefault(prop, []).append("RANGE")

    repo._db = SimpleNamespace(
        select_graph=lambda _name: SimpleNamespace(create_node_range_index=create_node_range_index),
        client=SimpleNamespace(execute_command=lambda *a, **k: None),
    )

    def execute(query, *args, **kwargs):
        if query == "CALL db.indexes()":
            return current_indexes
        if query == "CALL db.constraints()":
            return _constraints()
        return []

    monkeypatch.setattr(repo, "execute", execute)

    # Existing store reports not-ready before bootstrap.
    assert not schema.phase_one_schema_ready(repo, require_graphiti=False, schema_only=True)

    # Startup bootstrap creates only the missing Episodic.resolved_episode_uuid index.
    result = schema.bootstrap_phase_one(repo, require_graphiti=False, schema_only=True)
    assert result.success
    assert created == [("Episodic", ("resolved_episode_uuid",))]
    assert schema.phase_one_schema_ready(repo, require_graphiti=False, schema_only=True)


@pytest.mark.online
def test_falkor_bootstrap_reports_resolved_episode_uuid_index_operational(tmp_path):
    pytest.importorskip("redislite.falkordb_client")

    repo = FalkorLiteRepository(tmp_path / "resolved_idx.rdb")
    try:
        result = schema.bootstrap_phase_one(repo, require_graphiti=False, schema_only=True)
        assert result.success, result.failures
        assert schema.phase_one_schema_ready(repo, require_graphiti=False, schema_only=True)
        indexes = repo.execute("CALL db.indexes()", timeout_s=3)
        assert any(
            row.get("entitytype") == "NODE"
            and row.get("label") == "Episodic"
            and row.get("status") == "OPERATIONAL"
            and "RANGE" in row.get("types", {}).get("resolved_episode_uuid", [])
            for row in indexes
        )
    finally:
        repo.close()


@pytest.mark.online
def test_a_store_with_data_builds_the_twin_index_and_lookups_use_it(tmp_path):
    """An upgrade: the store was written, and closed, by a version without the index (#1349)."""
    pytest.importorskip("redislite.falkordb_client")
    path = tmp_path / "existing.rdb"
    repo = FalkorLiteRepository(path)
    try:
        repo.execute("CREATE INDEX FOR (n:Episodic) ON (n.uuid)")  # Graphiti's own
        assert schema.bootstrap_phase_one(repo).success
        repo.execute("DROP INDEX FOR (n:Episodic) ON (n.resolved_episode_uuid)")
        repo.execute(
            "UNWIND range(1, 500) AS i "
            "CREATE (:Episodic {uuid: 'q' + i, resolved_episode_uuid: 'e' + i, content: 'text ' + i}), "
            "(:Episodic {uuid: 'e' + i, content: 'text ' + i})"
        )
    finally:
        repo.close()

    repo = FalkorLiteRepository(path)
    try:
        assert not schema.phase_one_schema_ready(repo, require_graphiti=False)
        result = schema.bootstrap_phase_one(repo)
        assert result.success, result.failures
        assert schema.phase_one_schema_ready(repo, require_graphiti=False)
        graph = repo._get_db().select_graph(repo.database)
        for lookup in (
            "MATCH (q:Episodic) WHERE q.resolved_episode_uuid = 'e7' RETURN q.uuid AS uuid",
            # The shape of the change-label lookup, which runs on every recall.
            "MATCH (q:Episodic) WHERE q.uuid IN ['e7'] OR q.resolved_episode_uuid IN ['e7'] RETURN q.uuid AS uuid",
        ):
            plan = str(graph.explain(lookup))
            assert "Index Scan" in plan and "Label Scan" not in plan, plan
            assert "q7" in {row["uuid"] for row in repo.execute(lookup)}
    finally:
        repo.close()


def _range_properties(repo):
    return {
        row["label"]: {prop for prop, kinds in row["types"].items() if "RANGE" in kinds}
        for row in repo.execute("CALL db.indexes()")
        if row["entitytype"] == "NODE"
    }


@pytest.mark.online
def test_no_lazy_schema_step_adds_an_index_to_a_label_startup_indexed(tmp_path):
    """These steps run beside saves, and a new index property on a saved label can drop links (#1633)."""
    pytest.importorskip("redislite.falkordb_client")
    from menhir.infrastructure.falkor_backend.projection_lifecycle_core import (
        _FALKOR_INDEX_DDL,
    )
    from menhir.infrastructure.falkor_backend.todos_and_artifacts import (
        FalkorWorkArtifactRepository,
    )

    repo = FalkorLiteRepository(tmp_path / "lazy.rdb")
    try:
        assert schema.bootstrap_phase_one(repo).success
        schema.ensure_evidence_lifecycle_schema(repo)
        before = _range_properties(repo)
        assert {"Entity", "Episodic"} <= set(before)

        schema.activate_scalar_state(repo)
        assert FalkorWorkArtifactRepository(repo).activate_artifact_reconciliation_schema()["ready"]
        for ddl in _FALKOR_INDEX_DDL:
            repo.execute(ddl)

        after = _range_properties(repo)
        assert "TypedAssertion" in after and "ProjectionWorkState" in after  # the steps did run
        assert {label: after[label] for label in before} == before
        assert schema.scalar_state_schema_ready(repo)
    finally:
        repo.close()


@pytest.mark.online
def test_an_existing_store_gets_the_scalar_entity_index_at_startup(tmp_path):
    pytest.importorskip("redislite.falkordb_client")
    path = tmp_path / "existing.rdb"
    repo = FalkorLiteRepository(path)
    try:
        assert schema.bootstrap_phase_one(repo).success
        if "ss_view_key_current" in _range_properties(repo)["Entity"]:
            repo.execute("DROP INDEX FOR (n:Entity) ON (n.ss_view_key_current)")
        # Duplicates that uniqueness would refuse: startup must index them, not judge them.
        repo.execute("UNWIND range(1, 2) AS i CREATE (:Entity {uuid: 'v' + i, ss_view_key_current: 'same'})")
    finally:
        repo.close()

    repo = FalkorLiteRepository(path)
    try:
        assert not schema.phase_one_schema_ready(repo, require_graphiti=False, schema_only=True)
        result = schema.bootstrap_phase_one(repo)
        assert result.success, result.failures
        assert "ss_view_key_current" in _range_properties(repo)["Entity"]
        assert schema.phase_one_schema_ready(repo, require_graphiti=False)
    finally:
        repo.close()


def _building_store(tmp_path, monkeypatch, status_at):
    """A store whose Episodic index reports ``status_at(seconds waited)``, on a clock that only sleep moves."""
    from types import SimpleNamespace

    repo = FalkorLiteRepository(tmp_path / "building.rdb")
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(schema, "time", SimpleNamespace(
        monotonic=lambda: clock.now, sleep=lambda _s: setattr(clock, "now", clock.now + 1)))
    monkeypatch.setattr(repo, "_get_db", lambda: SimpleNamespace(select_graph=lambda _name: None))

    def execute(query, *args, **kwargs):
        if query == "CALL db.constraints()":
            return _constraints()
        rows = _indexes()
        for label, props in schema.UNIQUE_NODES:
            rows.append({"label": label, "entitytype": "NODE", "status": "OPERATIONAL",
                         "types": {prop: ["RANGE"] for prop in props}})
        next(row for row in rows if row["label"] == "Episodic")["status"] = status_at(clock.now)
        return rows

    monkeypatch.setattr(repo, "execute", execute)
    return repo, clock


def test_startup_waits_while_a_large_index_build_advances(tmp_path, monkeypatch):
    repo, clock = _building_store(
        tmp_path, monkeypatch,
        lambda now: "OPERATIONAL" if now >= 60 else f"[Indexing] {int(now // 5)}/12: UNDER CONSTRUCTION")
    result = schema.bootstrap_phase_one(repo, schema_only=True)
    assert result.success, result.failures
    assert clock.now == 60


def test_startup_refuses_an_index_build_that_stalls(tmp_path, monkeypatch):
    repo, clock = _building_store(
        tmp_path, monkeypatch,
        lambda now: f"[Indexing] {min(int(now), 20)}/80: UNDER CONSTRUCTION")
    result = schema.bootstrap_phase_one(repo, schema_only=True)
    assert not result.success
    assert "startup deadline" in result.failures[0]
    assert clock.now == 20 + schema._SCHEMA_STALL_S


def _building_extra_row_store(tmp_path, monkeypatch, status_at, extra_row):
    """A ready node schema plus one extra row reporting ``status_at(seconds waited)``."""
    from types import SimpleNamespace

    repo = FalkorLiteRepository(tmp_path / "extra-building.rdb")
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(schema, "time", SimpleNamespace(
        monotonic=lambda: clock.now, sleep=lambda _s: setattr(clock, "now", clock.now + 1)))
    monkeypatch.setattr(repo, "_get_db", lambda: SimpleNamespace(select_graph=lambda _name: None))

    def execute(query, *args, **kwargs):
        if query == "CALL db.constraints()":
            return _constraints()
        rows = _indexes()
        for label, props in schema.UNIQUE_NODES:
            rows.append({"label": label, "entitytype": "NODE", "status": "OPERATIONAL",
                         "types": {prop: ["RANGE"] for prop in props}})
        rows.append({**extra_row, "status": status_at(clock.now)})
        return rows

    monkeypatch.setattr(repo, "execute", execute)
    return repo, clock


RELATIONSHIP_ROW = {"label": "RELATES_TO", "entitytype": "RELATIONSHIP", "types": {}}
FULLTEXT_ROW = {"label": "Entity", "entitytype": "NODE", "types": {"name": ["FULLTEXT"]}}


def test_relationship_index_under_construction_is_not_ready(tmp_path, monkeypatch):
    repo, _clock = _building_extra_row_store(
        tmp_path, monkeypatch,
        lambda _now: "[Indexing] 1/80: UNDER CONSTRUCTION", RELATIONSHIP_ROW)
    assert not schema._schema_ready(repo, require_graphiti=False)


def test_fulltext_index_under_construction_is_not_ready(tmp_path, monkeypatch):
    repo, _clock = _building_extra_row_store(
        tmp_path, monkeypatch, lambda _now: "UNDER CONSTRUCTION", FULLTEXT_ROW)
    assert not schema._schema_ready(repo, require_graphiti=False)


def test_operational_relationship_and_fulltext_rows_are_ready(tmp_path, monkeypatch):
    for name, extra_row in (("relationship", RELATIONSHIP_ROW), ("fulltext", FULLTEXT_ROW)):
        path = tmp_path / name
        path.mkdir()
        repo, _clock = _building_extra_row_store(path, monkeypatch, lambda _now: "OPERATIONAL", extra_row)
        assert schema._schema_ready(repo, require_graphiti=False)


def test_startup_waits_while_a_relationship_index_build_advances(tmp_path, monkeypatch):
    repo, clock = _building_extra_row_store(
        tmp_path, monkeypatch,
        lambda now: "OPERATIONAL" if now >= 60 else f"[Indexing] {int(now // 5)}/12: UNDER CONSTRUCTION",
        RELATIONSHIP_ROW)
    result = schema.bootstrap_phase_one(repo, schema_only=True)
    assert result.success, result.failures
    assert clock.now == 60


def test_startup_refuses_a_relationship_index_build_that_stalls(tmp_path, monkeypatch):
    repo, clock = _building_extra_row_store(
        tmp_path, monkeypatch,
        lambda now: f"[Indexing] {min(int(now), 20)}/80: UNDER CONSTRUCTION", RELATIONSHIP_ROW)
    result = schema.bootstrap_phase_one(repo, schema_only=True)
    assert "startup deadline" in result.failures[0]
    assert clock.now == 20 + schema._SCHEMA_STALL_S


@pytest.mark.online
@pytest.mark.skipif(sys.platform == "win32", reason="embedded FalkorDBLite runs on Linux only")
def test_real_startup_waits_for_a_relationship_index_build(tmp_path):
    """Startup must not return while FalkorDB still builds an index on existing edges."""
    pytest.importorskip("redislite.falkordb_client")

    def building(rows):
        return [row for row in rows if "UNDER CONSTRUCTION" in str(row.get("status") or "")]

    repo = FalkorLiteRepository(tmp_path / "index-build.rdb")
    try:
        # Long facts make the full-text build last seconds, well past the rest of startup.
        words = " ".join(f"w{i}" for i in range(200))
        repo.execute("CREATE (:Entity {uuid: \"a\"}), (:Entity {uuid: \"b\"})")
        for start in range(0, 100_000, 10_000):
            repo.execute(
                "MATCH (a:Entity {uuid: \"a\"}), (b:Entity {uuid: \"b\"}) "
                "UNWIND range($start, $start + 9999) AS i "
                "CREATE (a)-[:RELATES_TO {uuid: toString(i), fact: $words + i}]->(b)",
                {"start": start, "words": words},
            )
        # Graphiti gives the label a range index first, so the full-text one is a second build.
        repo.execute("CREATE INDEX FOR ()-[e:RELATES_TO]-() ON (e.uuid)")
        # A store that already has the required indexes. On a new one, startup queues its own
        # builds behind this one and so waits for it anyway.
        assert schema.bootstrap_phase_one(repo, schema_only=True).success
        repo.execute("CREATE FULLTEXT INDEX FOR ()-[e:RELATES_TO]-() ON (e.fact)")
        before = building(repo.execute("CALL db.indexes()"))
        assert [row["label"] for row in before] == ["RELATES_TO"], "the build ended too soon to test"

        result = schema.bootstrap_phase_one(repo, schema_only=True)

        assert result.success, result.failures
        assert building(repo.execute("CALL db.indexes()")) == []
    finally:
        repo.close(force=True)
