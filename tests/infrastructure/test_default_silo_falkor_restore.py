"""Synthetic Stage 0 recovery rehearsal for a single embedded FalkorDBLite RDB."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from click import unstyle
from click.testing import Result
import pytest
from typer.testing import CliRunner

from menhir.infrastructure.falkor import FalkorLiteRepository


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _nodes(store: FalkorLiteRepository) -> list[tuple[str, list[str], dict[str, Any]]]:
    rows = store.execute(
        """
        MATCH (n)
        RETURN coalesce(n.uuid, n.turn_id, n.namespace_key, 'watermark:' + n.group_id) AS key,
               labels(n) AS labels, properties(n) AS props
        ORDER BY key
        """
    )
    return [(row["key"], sorted(row["labels"]), row["props"]) for row in rows]


def _relationships(store: FalkorLiteRepository) -> list[dict[str, Any]]:
    return store.execute(
        """
        MATCH (a)-[r]->(b)
        RETURN a.uuid AS source, type(r) AS relation, b.turn_id AS target, properties(r) AS props
        ORDER BY source, relation, target
        """
    )


@pytest.mark.online
def test_frozen_falkor_backup_restores_populated_default_silo_and_pending_work(tmp_path: Path) -> None:
    pytest.importorskip("redislite.falkordb_client")
    from menhir.cli import app

    source_path = tmp_path / "source.rdb"
    archive_dir = tmp_path / "backup"
    archive_dir.mkdir()
    archive_path = archive_dir / "frozen.rdb"
    interrupted_path = tmp_path / "interrupted.rdb"
    rolled_back_path = tmp_path / "rolled-back.rdb"

    # No Menhir services, providers, migrations or workers are constructed.
    # Keep the physical field values independent of live normalization helpers.
    with FalkorLiteRepository(source_path) as source:
        source.execute(
            """
            CREATE (legacy:Episodic {uuid: 'alias', namespace: 'default', group_id: '',
                                     processing_state: 'READY', ingest_key: 'legacy-retry-fixture',
                                     ingest_request_sha256: $legacy_digest}),
                   (:Episodic {uuid: 'blank', namespace: '', group_id: '',
                               processing_state: 'PENDING', processing_stage: 'queued',
                               processing_attempts: 0, ingest_key: 'retry-fixture',
                               ingest_request_sha256: $pending_digest}),
                   (:Episodic {uuid: 'group-only', group_id: ''}),
                   (:Episodic {uuid: 'named', namespace: 'SampleTeam', group_id: 'SampleTeam'}),
                   (:Entity {uuid: 'legacy-view', namespace: 'default', group_id: 'default',
                             view_kind: 'scalar_state', view_current: true,
                             view_key: 'legacy-view:default:sample',
                             ss_view_key_current: 'legacy-view:default:sample'}),
                   (:Entity {uuid: 'structure', group_id: '', structure_project: 'demo',
                             structure_path: 'src/demo.py'}),
                   (:EvidenceNamespaceFence {namespace_key: 'default', erasure_epoch: 3}),
                   (:CountingConsolidationWatermark {group_id: 'default', epoch: 7}),
                   (evidence:TurnEvidence {turn_id: 'turn-1', turn_key: 'fixture-turn-key',
                                           namespace: 'default'}),
                   (legacy)-[:ADMITTED_ON]->(evidence)
            """,
            {"legacy_digest": "a" * 64, "pending_digest": "b" * 64},
        )
        identity = source.snapshot_store_identity()
        baseline_nodes = _nodes(source)
        baseline_edges = _relationships(source)

    expected_pending = {
        "uuid": "blank", "namespace": "", "group_id": "", "processing_state": "PENDING",
        "processing_stage": "queued", "processing_attempts": 0, "ingest_key": "retry-fixture",
        "ingest_request_sha256": "b" * 64,
    }
    assert baseline_nodes == [
        ("alias", ["Episodic"], {
            "uuid": "alias", "namespace": "default", "group_id": "", "processing_state": "READY",
            "ingest_key": "legacy-retry-fixture", "ingest_request_sha256": "a" * 64,
        }),
        ("blank", ["Episodic"], expected_pending),
        ("default", ["EvidenceNamespaceFence"], {"namespace_key": "default", "erasure_epoch": 3}),
        ("group-only", ["Episodic"], {"uuid": "group-only", "group_id": ""}),
        ("legacy-view", ["Entity"], {
            "uuid": "legacy-view", "namespace": "default", "group_id": "default",
            "view_kind": "scalar_state", "view_current": True,
            "view_key": "legacy-view:default:sample", "ss_view_key_current": "legacy-view:default:sample",
        }),
        ("named", ["Episodic"], {"uuid": "named", "namespace": "SampleTeam", "group_id": "SampleTeam"}),
        ("structure", ["Entity"], {
            "uuid": "structure", "group_id": "", "structure_project": "demo", "structure_path": "src/demo.py",
        }),
        ("turn-1", ["TurnEvidence"], {"turn_id": "turn-1", "turn_key": "fixture-turn-key", "namespace": "default"}),
        ("watermark:default", ["CountingConsolidationWatermark"], {"group_id": "default", "epoch": 7}),
    ]
    assert baseline_edges == [
        {"source": "alias", "relation": "ADMITTED_ON", "target": "turn-1", "props": {}}
    ]

    frozen_digest = _sha256(source_path)
    with FalkorLiteRepository(source_path).frozen_snapshot_copy(archive_path):
        assert _sha256(archive_path) == frozen_digest

    runner = CliRunner()

    def restore(destination: Path, *, attest_offline: bool = True) -> Result:
        assert _sha256(archive_path) == frozen_digest
        args = ["ingest-replay-init", str(destination), "--from-rdb", str(archive_path)]
        if attest_offline:
            args.append("--offline-snapshot")
        result = runner.invoke(app, args)
        assert _sha256(archive_path) == frozen_digest
        assert not list(tmp_path.glob("menhir-rdb-*"))
        return result

    def check_restored_checkpoint(restored: FalkorLiteRepository) -> None:
        assert restored.snapshot_store_identity(create=False) == identity
        assert _nodes(restored) == baseline_nodes
        assert _relationships(restored) == baseline_edges

    unattested = restore(interrupted_path, attest_offline=False)
    assert unattested.exit_code == 2 and "--from-rdb requires --offline-snapshot" in unstyle(unattested.output)
    assert not interrupted_path.exists()

    result = restore(interrupted_path)
    assert result.exit_code == 0, result.output
    assert result.output.strip() == identity[0]

    # Simulate an abort after a persisted change to the first restore only, not a process crash.
    lease_deadline = "2026-01-01T00:00:00+00:00"
    with pytest.raises(InterruptedError, match="fixture rehearsal interrupted"):
        with FalkorLiteRepository(interrupted_path) as interrupted:
            check_restored_checkpoint(interrupted)
            interrupted.execute(
                """
                MATCH (n:Episodic {uuid: 'blank'})
                SET n.processing_state = 'ENRICHING', n.processing_attempts = 1,
                    n.processing_owner = 'fixture-worker', n.processing_lease_expires_at = $lease_deadline
                """,
                {"lease_deadline": lease_deadline},
            )
            interrupted.persist_snapshot()
            raise InterruptedError("fixture rehearsal interrupted")
    with FalkorLiteRepository(interrupted_path) as restarted:
        changed_pending = {
            **expected_pending, "processing_state": "ENRICHING", "processing_attempts": 1,
            "processing_owner": "fixture-worker", "processing_lease_expires_at": lease_deadline,
        }
        expected_restarted = baseline_nodes.copy()
        expected_restarted[1] = ("blank", ["Episodic"], changed_pending)
        assert restarted.snapshot_store_identity(create=False) == identity
        assert _nodes(restarted) == expected_restarted
        assert _relationships(restarted) == baseline_edges

    interrupted_digest = _sha256(interrupted_path)
    refused = restore(interrupted_path)
    assert refused.exit_code == 2 and "the destination RDB already exists" in unstyle(refused.output)
    assert _sha256(interrupted_path) == interrupted_digest

    result = restore(rolled_back_path)
    assert result.exit_code == 0, result.output
    assert result.output.strip() == identity[0]
    with FalkorLiteRepository(rolled_back_path) as rolled_back:
        check_restored_checkpoint(rolled_back)
    assert _sha256(source_path) == _sha256(archive_path) == frozen_digest
