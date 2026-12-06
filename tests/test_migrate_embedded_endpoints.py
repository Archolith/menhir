"""Paid ``ingest-migrate`` accepts offline FalkorDBLite endpoints (#109).

These cover the CLI contract added when the paid migration stopped requiring Bolt: the
``--offline-snapshot`` attestation, the refusal of an RDB that aliases a run file, and the
acceptance of ``falkor:`` syntax in either graph position. The end-to-end paid transfer on a
real embedded target lives in ``tests/infrastructure/test_migrate_backend_parity.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click import unstyle
from typer.testing import CliRunner

from menhir.cli import app

pytestmark = pytest.mark.unit

_BOLT = "bolt://127.0.0.1:7688"


def _args(
    manifest: str, source: str, target: str, *, sidecar: str, run_db: str,
    journal: str | None = None, offline: bool = False,
) -> list[str]:
    args = [
        "ingest-migrate", manifest, source, target,
        "--namespace", "ns", "--max-spend", "1.0",
        "--sidecar", sidecar, "--run-db", run_db,
    ]
    if journal is not None:
        args += ["--journal-db", journal]
    if offline:
        args.append("--offline-snapshot")
    return args


@pytest.mark.parametrize("embedded_position", ["source", "target"])
def test_migrate_requires_offline_attestation_for_falkor(
    tmp_path: Path, embedded_position: str
) -> None:
    rdb = tmp_path / "graph.rdb"
    locator = f"falkor:{rdb.as_posix()}"
    source, target = (
        (locator, _BOLT) if embedded_position == "source" else (_BOLT, locator)
    )
    result = CliRunner().invoke(app, _args(
        str(tmp_path / "snapshot.json"), source, target,
        sidecar=str(tmp_path / "sidecar.sqlite"), run_db=str(tmp_path / "run.sqlite"),
    ))
    assert result.exit_code == 2
    assert "--offline-snapshot" in unstyle(result.output)


@pytest.mark.parametrize("role", ["manifest", "sidecar", "journal", "run_db"])
def test_migrate_rejects_an_rdb_aliasing_a_run_file(tmp_path: Path, role: str) -> None:
    rdb = tmp_path / "graph.rdb"
    files = {
        "manifest": str(tmp_path / "snapshot.json"),
        "sidecar": str(tmp_path / "sidecar.sqlite"),
        "journal": str(tmp_path / "journal.sqlite"),
        "run_db": str(tmp_path / "run.sqlite"),
    }
    files[role] = str(rdb)
    result = CliRunner().invoke(app, _args(
        files["manifest"], _BOLT, f"falkor:{rdb.as_posix()}",
        sidecar=files["sidecar"], run_db=files["run_db"], journal=files["journal"],
        offline=True,
    ))
    assert result.exit_code == 2
    assert "RDB cannot also be" in result.output


def test_migrate_accepts_falkor_endpoints_past_syntax(tmp_path: Path) -> None:
    # A falkor source used to be rejected as "not a direct Bolt URI". It must now reach the
    # manifest read: an invalid manifest is reported, not the endpoint syntax.
    manifest = tmp_path / "snapshot.json"
    manifest.write_text("{not valid json", encoding="utf-8")
    rdb = tmp_path / "graph.rdb"
    result = CliRunner().invoke(app, _args(
        str(manifest), f"falkor:{rdb.as_posix()}", _BOLT,
        sidecar=str(tmp_path / "sidecar.sqlite"), run_db=str(tmp_path / "run.sqlite"),
        offline=True,
    ))
    assert result.exit_code == 2
    assert "explicit port" not in result.output
    assert "manifest must be valid JSON" in result.output


def test_migrate_still_requires_a_direct_bolt_uri_for_a_bolt_endpoint(tmp_path: Path) -> None:
    # Removing the blanket Bolt requirement must not loosen the Bolt syntax check itself.
    result = CliRunner().invoke(app, _args(
        str(tmp_path / "snapshot.json"), "bolt://no-port", _BOLT,
        sidecar=str(tmp_path / "sidecar.sqlite"), run_db=str(tmp_path / "run.sqlite"),
    ))
    assert result.exit_code == 2
    assert "explicit port" in result.output
